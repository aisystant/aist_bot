"""/me below T3 shows the stage line too (WP-602 Ф17, pilot check 16.12.2026: a newcomer saw the
stage only on the diagnosis result screen)."""
import importlib
from unittest.mock import AsyncMock, MagicMock

import pytest

import handlers.twin as twin
from core.learner_stage import StageSources

DASHBOARD = "📋 *Ter — Мой прогресс*\n\n📊 *Активность:* 0 дней на неделе  |  0 всего"
SELF_ASSESSED = {"status": "self_assessment", "stage": 2, "as_of": "2026-12-16T14:55:00Z", "assigned_by": None,
                 "assigned_stage": None, "self_assessment_stage": 2, "missing": ["activity"], "next_step": None}


def _gateway(monkeypatch, *, connected=True, degree=None, degree_error=None):
    gw = MagicMock()
    gw.is_connected = MagicMock(return_value=connected)
    gw.dt_read_degree = AsyncMock(return_value=degree, side_effect=degree_error)
    # The package re-exports the client object under the module's name: patch the module itself.
    monkeypatch.setattr(importlib.import_module("clients.gateway_mcp"), "gateway_mcp", gw)
    return gw


def test_stage_line_goes_right_under_the_title():
    text = twin._with_stage_line(DASHBOARD, "⚡ Ступень: Практикующий (2/5)")

    assert text.split("\n")[:3] == ["📋 *Ter — Мой прогресс*", "", "⚡ Ступень: Практикующий (2/5)"]
    assert text.endswith("0 всего")
    assert twin._with_stage_line(DASHBOARD, None) == DASHBOARD


async def test_newcomer_after_diagnosis_sees_the_self_assessed_stage(monkeypatch):
    _gateway(monkeypatch)
    monkeypatch.setattr(twin, "load_stage_sources", AsyncMock(return_value=StageSources(platform=SELF_ASSESSED)))

    line = await twin._basic_stage_line(42, "ru")

    assert line is not None and "Практикующий (2/5)" in line and "16.12.2026" in line


async def test_qualified_person_gets_no_stage_line(monkeypatch):
    _gateway(monkeypatch, degree={"level": "Работник", "numeric": 25})
    monkeypatch.setattr(twin, "load_stage_sources", AsyncMock(return_value=StageSources(platform=SELF_ASSESSED)))

    assert await twin._basic_stage_line(42, "ru") is None


async def test_failed_qualification_read_shows_no_stage(monkeypatch):
    _gateway(monkeypatch, degree_error=TimeoutError("down"))
    sources = AsyncMock()
    monkeypatch.setattr(twin, "load_stage_sources", sources)

    assert await twin._basic_stage_line(42, "ru") is None
    sources.assert_not_awaited()


@pytest.mark.parametrize("platform", [{"status": "unknown", "stage": None}])
async def test_no_stage_known_means_no_line(monkeypatch, platform):
    _gateway(monkeypatch, connected=False)
    monkeypatch.setattr(twin, "load_stage_sources", AsyncMock(return_value=StageSources(platform=platform)))

    assert await twin._basic_stage_line(42, "ru") is None
