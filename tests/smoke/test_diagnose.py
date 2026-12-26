"""
Smoke-тесты WP-318 Ф11: /diagnose handler + cp_assessment queries + progress cp-section.

Проверяет:
1. Импорты без ошибок (handlers/diagnose.py, db/queries/cp_assessment.py)
2. _show_cp_profile() — рендер с данными и без
3. MANDATORY_SLOTS совпадает с PD.FORM.089
"""

import sys
import os
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path or sys.path.index(_PROJECT_ROOT) > 0:
    sys.path.insert(0, _PROJECT_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("KNOWLEDGE_MCP_URL", "https://fake-mcp.test/mcp")
os.environ.setdefault("USE_STATE_MACHINE", "false")

import pytest
from unittest.mock import AsyncMock, MagicMock, patch


# ─── 1. Импорты ────────────────────────────────────────────

class TestDiagnoseImports:
    def test_import_handler(self):
        from handlers.diagnose import diagnose_router
        assert diagnose_router is not None

    def test_import_cp_assessment_queries(self):
        from db.queries.cp_assessment import (
            get_latest_cp_assessment,
            MANDATORY_SLOTS,
            CP_TTL_DAYS,
        )
        # WP-370: align with PD.FORM.089 v5.0 — cp.iwe → informational, mandatory = 5.
        assert len(MANDATORY_SLOTS) == 5
        assert set(MANDATORY_SLOTS) == {"cp.rhy", "cp.wld", "cp.skl", "cp.int", "cp.agt"}
        assert "cp.iwe" not in MANDATORY_SLOTS  # informational по v5.0
        assert CP_TTL_DAYS == 180

    def test_bot_has_no_direct_cp_assessment_writer(self):
        # WP-578 Ф21.4: the self-assessment is written by the learning-context service tool only;
        # the bot's own INSERT path was removed and its table right is revoked separately.
        import db.queries.cp_assessment as cp_queries
        assert not hasattr(cp_queries, "save_cp_assessment")

    def test_import_progress_labels(self):
        from states.utilities.progress import ProgressState
        assert hasattr(ProgressState, '_CP_STAGE_LABELS')
        assert hasattr(ProgressState, '_CP_SLOT_LABELS')
        assert len(ProgressState._CP_STAGE_LABELS) == 5
        assert len(ProgressState._CP_SLOT_LABELS) == 6


# ─── 2. _show_cp_profile() rendering ──────────────────────

class TestShowCpProfile:
    def _make_state(self):
        from states.utilities.progress import ProgressState
        state = ProgressState.__new__(ProgressState)
        return state

    @pytest.mark.asyncio
    async def test_renders_no_profile(self):
        """Без cp-профиля — показывает приглашение пройти диагностику."""
        state = self._make_state()
        sent = []

        async def fake_show_section(user, text, keyboard, callback=None):
            sent.append(text)

        state._show_section = fake_show_section

        fake_user = {"chat_id": 123, "language": "ru", "current_context": "{}"}
        await state._show_cp_profile(fake_user, {"cp_profile": None}, "ru")
        assert sent, "Должен отправить сообщение"
        assert "/diagnose" in sent[0], "Должен упомянуть /diagnose"

    @pytest.mark.asyncio
    async def test_renders_with_profile(self):
        """С cp-профилем — показывает ступень, bottleneck, поток."""
        state = self._make_state()
        sent = []

        async def fake_show_section(user, text, keyboard, callback=None):
            sent.append(text)

        state._show_section = fake_show_section

        cp = {
            "stage": 2,
            "bottleneck_slot": "cp.skl",
            "recommended_stream": "S2",
            "valid_until": "2026-11-16T12:00:00+00:00",
            "cp_scores": {
                "cp.rhy": 3, "cp.wld": 3, "cp.skl": 2,
                "cp.iwe": 3, "cp.int": 3, "cp.agt": 3,
            },
        }
        fake_user = {"chat_id": 123, "language": "ru", "current_context": "{}"}
        await state._show_cp_profile(fake_user, {"cp_profile": cp}, "ru")

        assert sent, "Должен отправить сообщение"
        text = sent[0]
        assert "Практикующий" in text, "Должен показать название ступени"
        assert "Навыки" in text, "Должен показать bottleneck по-русски (cp.skl→Навыки)"
        # Stored S2 = stage 2 → programme stage S1 by the admission table (WP-385 Ф18.2)
        assert "Этап программы: <b>S1 «Собранность»" in text, "Должен показать этап программы"
        assert "2026-11-16" in text, "Должен показать дату valid_until"
        assert "●" in text, "Должен показать bar-профиль"

    @pytest.mark.asyncio
    async def test_valid_until_none_safe(self):
        """valid_until = None не должен вызывать TypeError."""
        state = self._make_state()
        sent = []

        async def fake_show_section(user, text, keyboard, callback=None):
            sent.append(text)

        state._show_section = fake_show_section

        cp = {
            "stage": 3,
            "bottleneck_slot": "cp.iwe",
            "recommended_stream": "S3",
            "valid_until": None,
            "cp_scores": {},
        }
        fake_user = {"chat_id": 123, "language": "ru", "current_context": "{}"}
        # Не должен упасть
        await state._show_cp_profile(fake_user, {"cp_profile": cp}, "ru")
        assert sent
        assert "—" in sent[0], "Должен показать '—' вместо даты"


# ─── 3. WP-370: Pack-sync drift detector ──────────────────

class TestPackSyncDrift:
    """Анти-drift тест: MANDATORY_SLOTS должен совпадать с PD.FORM.089 §2 «Стержневые для расчёта ступени».

    Source: PACK-personal/.../formalizations/PD.FORM.089-learner-rcs.md
    Если spec изменится → этот тест должен fail и заставить синхронизировать.
    """

    EXPECTED_FROM_FORM089 = {"cp.rhy", "cp.wld", "cp.skl", "cp.int", "cp.agt"}

    def test_mandatory_matches_form089(self):
        from db.queries.cp_assessment import MANDATORY_SLOTS
        assert set(MANDATORY_SLOTS) == self.EXPECTED_FROM_FORM089, (
            "MANDATORY_SLOTS дрейфует от PD.FORM.089 v5.0 §2 «Стержневые для расчёта ступени». "
            "Обнови один из двух источников или зафиксируй drift в issue."
        )

    def test_cp_iwe_informational_not_mandatory(self):
        """v5.0 явно: cp.iwe и cp.cre — informational. Не должны быть в MANDATORY_SLOTS."""
        from db.queries.cp_assessment import MANDATORY_SLOTS
        assert "cp.iwe" not in MANDATORY_SLOTS
        assert "cp.cre" not in MANDATORY_SLOTS
