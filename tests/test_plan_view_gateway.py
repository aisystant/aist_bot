"""WP-262 F4: the plan screens read plans through the platform, not GitHub.

Covers clients.gateway_mcp.GatewayMCPClient.personal_day_plan / personal_week_plan (outcome
classification), helpers.plan_view.plan_view (the person's date, no guessed date without a time
zone, one text per outcome, the PLANS_VIA_GATEWAY kill switch) and that neither plan screen reads
GitHub itself.
"""

import ast
import importlib
import json
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

# the module, not the `gateway_mcp` client instance that the clients package re-exports
gw = importlib.import_module("clients.gateway_mcp")
pv = importlib.import_module("helpers.plan_view")

USER = 424242
DAY = {"source": "DS-my-strategy", "file": "current/DayPlan 2026-12-05.md", "date": "2026-12-05",
       "day_closed": False, "today_utc": "2026-12-05", "is_today_utc": True, "headings": [],
       "content": "# Day Plan: 5 декабря", "truncated": False}
WEEK = {"source": "DS-my-strategy", "kind": "plan", "file": "current/WeekPlan W49 2026-11-30.md", "week": 49,
        "week_start": "2026-11-30", "archived": False, "headings": [], "content": "# WeekPlan W49", "truncated": False}


def _text_result(payload, **extra):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], **extra}


async def _plan_call(method, result, error_code="ok", expected_tool=None, expected_args=None, **kwargs):
    """Run a plan read against a fake _call that returns `result` and sets `error_code`."""
    client = gw.GatewayMCPClient("https://gw.test/mcp")
    seen = {}

    async def fake_call(tool_name, arguments, telegram_user_id=None, timeout=None, best_effort=False, bearer=None):
        seen.update(tool=tool_name, args=arguments, user=telegram_user_id, best_effort=best_effort)
        gw._last_call_error.set(error_code)
        return result

    with patch.object(client, "_call", fake_call):
        outcome = await getattr(client, method)(USER, **kwargs)
    if expected_tool:
        assert seen == {"tool": expected_tool, "args": expected_args, "user": USER, "best_effort": True}
    return outcome


# ---- gateway client: outcome of the platform tools


async def test_day_plan_of_a_date_is_asked_with_that_date_and_returned_whole():
    outcome = await _plan_call("personal_day_plan", _text_result(DAY), expected_tool="personal_day_plan",
                               expected_args={"date": "2026-12-05"}, date="2026-12-05")
    assert outcome == (gw.PLAN_OK, DAY)


async def test_day_plan_without_a_date_asks_for_the_latest():
    await _plan_call("personal_day_plan", _text_result(DAY), expected_tool="personal_day_plan", expected_args={})


@pytest.mark.parametrize("kind", ["plan", "report"])
async def test_week_plan_passes_the_kind(kind):
    outcome = await _plan_call("personal_week_plan", _text_result(WEEK), expected_tool="personal_week_plan",
                               expected_args={"kind": kind}, kind=kind)
    assert outcome[0] == gw.PLAN_OK


@pytest.mark.parametrize(
    "error_code, outcome",
    [("not_authorized", gw.PLAN_NO_SIGNIN), ("token_expired", gw.PLAN_NO_SIGNIN),
     ("no_subscription", gw.PLAN_NO_SUBSCRIPTION), ("timeout", gw.PLAN_UNAVAILABLE),
     ("circuit_open", gw.PLAN_UNAVAILABLE), ("http_error", gw.PLAN_UNAVAILABLE)],
)
async def test_no_answer_is_classified_by_the_call_error(error_code, outcome):
    assert await _plan_call("personal_day_plan", None, error_code) == (outcome, {})


@pytest.mark.parametrize(
    "result, outcome",
    [
        (_text_result("Pass rejected", isError=True, error_code="auth"), gw.PLAN_NO_SIGNIN),
        (_text_result("Для этого инструмента требуется активная подписка", isError=True), gw.PLAN_NO_SUBSCRIPTION),
        (_text_result({"error": "not_found", "message": "Репозиторий управления не найден", "sources": ["DS-notes"]},
                      isError=True, error_code="not_found"), gw.PLAN_REPO_NOT_FOUND),
        (_text_result({"error": "not_found", "message": "Плана дня на 2026-12-05 нет.", "today_utc": "2026-12-05"},
                      isError=True, error_code="not_found"), gw.PLAN_MISSING),
        (_text_result({"error": "source_ambiguous", "sources": ["A", "B"]}, isError=True, error_code="validation"),
         gw.PLAN_AMBIGUOUS),
        (_text_result({"error": "dependency_access_denied", "message": "Сервис отклонил доступ."}, isError=True,
                      error_code="auth"), gw.PLAN_REPO_ACCESS),
        (_text_result({"error": "github_not_connected"}, isError=True, error_code="upstream"), gw.PLAN_REPO_ACCESS),
        (_text_result({"error": "listing_too_large"}, isError=True, error_code="upstream"), gw.PLAN_UNAVAILABLE),
        (_text_result("not json at all"), gw.PLAN_UNAVAILABLE),
    ],
)
async def test_refusals_are_classified(result, outcome):
    assert (await _plan_call("personal_week_plan", result))[0] == outcome


# ---- plan_view: what the screen shows


@pytest.fixture
def gateway_on(monkeypatch):
    monkeypatch.setenv("PLANS_VIA_GATEWAY", "1")


def _client(time_zone=(gw.TIME_ZONE_SET, "Asia/Nicosia"), day=(gw.PLAN_OK, DAY), week=(gw.PLAN_OK, WEEK)):
    client = AsyncMock()
    client.person_time_zone.return_value = time_zone
    client.personal_day_plan.return_value = day
    client.personal_week_plan.return_value = week
    return client


async def _view(client, kind, lang="ru"):
    with patch.object(gw, "gateway_mcp", client), \
         patch("clients.github_strategy.github_strategy") as github:
        view = await pv.plan_view(USER, kind, lang)
    github.assert_not_called()
    assert not github.method_calls, "the gateway path must not read GitHub"
    return view


async def test_day_plan_is_asked_for_the_persons_own_date(gateway_on):
    client = _client(time_zone=(gw.TIME_ZONE_SET, "Pacific/Kiritimati"))
    view = await _view(client, pv.PLAN_DAY)
    expected = datetime.now(ZoneInfo("Pacific/Kiritimati")).date().isoformat()
    client.personal_day_plan.assert_awaited_once_with(USER, date=expected)
    assert view.content == DAY["content"] and view.note is None and view.message is None


@pytest.mark.parametrize("time_zone", [(gw.TIME_ZONE_UNSET, None), (gw.TIME_ZONE_INVALID_STORED, None),
                                       (gw.TIME_ZONE_UNAVAILABLE, None)])
async def test_without_a_time_zone_no_date_is_guessed_and_the_plan_date_is_named(gateway_on, time_zone):
    client = _client(time_zone=time_zone)
    view = await _view(client, pv.PLAN_DAY)
    client.personal_day_plan.assert_awaited_once_with(USER, date=None)
    assert "2026-12-05" in view.note and "пояс" in view.note
    assert "будущий" not in view.note


async def test_without_a_time_zone_a_plan_dated_after_utc_today_is_flagged(gateway_on):
    future = {**DAY, "date": "2026-12-06", "today_utc": "2026-12-05"}
    view = await _view(_client(time_zone=(gw.TIME_ZONE_UNSET, None), day=(gw.PLAN_OK, future)), pv.PLAN_DAY)
    assert "2026-12-06" in view.note and "будущий" in view.note


async def test_a_closed_day_is_shown_with_a_mark(gateway_on):
    view = await _view(_client(day=(gw.PLAN_OK, {**DAY, "day_closed": True})), pv.PLAN_DAY)
    assert view.content == DAY["content"] and "День закрыт" in view.note


async def test_missing_day_plan_names_the_date_and_marks_a_monday(gateway_on):
    client = _client(day=(gw.PLAN_MISSING, {"error": "not_found"}))
    with patch.object(pv, "_person_today", AsyncMock(return_value="2026-11-30")):
        view = await _view(client, pv.PLAN_DAY)
    assert view.content is None and "2026-11-30" in view.message and view.monday is True


@pytest.mark.parametrize("kind, tool_kind", [(pv.PLAN_WEEK, "plan"), (pv.PLAN_REPORT, "report")])
async def test_week_plan_and_report_come_from_the_week_tool(gateway_on, kind, tool_kind):
    client = _client()
    view = await _view(client, kind)
    client.personal_week_plan.assert_awaited_once_with(USER, tool_kind)
    client.personal_day_plan.assert_not_awaited()
    assert view.content == WEEK["content"]


@pytest.mark.parametrize(
    "outcome, payload, text",
    [(gw.PLAN_NO_SIGNIN, {}, "/connect"), (gw.PLAN_NO_SUBSCRIPTION, {}, "подпиской"),
     (gw.PLAN_REPO_NOT_FOUND, {"sources": []}, "Не нашёл репозиторий"),
     (gw.PLAN_REPO_ACCESS, {}, "Переподключи репозиторий"),
     (gw.PLAN_AMBIGUOUS, {"sources": ["DS-a", "DS-b"]}, "DS-a, DS-b"),
     (gw.PLAN_MISSING, {}, "Итоги недели не найдены"), (gw.PLAN_UNAVAILABLE, {}, "попробуй позже")],
)
async def test_each_refusal_has_its_own_text(gateway_on, outcome, payload, text):
    view = await _view(_client(week=(outcome, payload)), pv.PLAN_REPORT)
    assert view.content is None and text in view.message


@pytest.mark.parametrize("kind", [pv.PLAN_DAY, pv.PLAN_WEEK])
async def test_a_cut_plan_says_so(gateway_on, kind):
    view = await _view(_client(day=(gw.PLAN_OK, {**DAY, "truncated": True}), week=(gw.PLAN_OK, {**WEEK, "truncated": True})), kind)
    assert "показано начало" in view.note


async def test_strategist_message_with_a_note_stays_within_the_telegram_limit():
    from handlers.strategist import _format
    note = "н" * 300
    text = _format("# План\n" + "строка плана\n" * 2000, "ru", note=note)
    assert len(text) <= 4096
    assert text.startswith(f"<i>{note}</i>")


async def test_refusal_text_is_escaped_for_html(gateway_on):
    view = await _view(_client(week=(gw.PLAN_AMBIGUOUS, {"sources": ["<b>x</b>"]})), pv.PLAN_WEEK)
    assert "<b>" not in view.message and "&lt;b&gt;" in view.message


# ---- the kill switch


async def test_switch_off_reads_github_the_old_way(monkeypatch):
    monkeypatch.setenv("PLANS_VIA_GATEWAY", "0")
    client = _client()
    github = AsyncMock()
    github.get_week_plan.return_value = "# WeekPlan W49"
    github.get_strategy_repo_url.return_value = "https://github.com/o/DS-my-strategy"
    github.get_strategy_branch.return_value = "main"
    oauth = AsyncMock()
    oauth.is_connected.return_value = True
    oauth.get_strategy_repo.return_value = "o/DS-my-strategy"
    with patch.object(gw, "gateway_mcp", client), \
         patch("clients.github_strategy.github_strategy", github), \
         patch("clients.github_oauth.github_oauth", oauth):
        view = await pv.plan_view(USER, pv.PLAN_WEEK, "ru")
    assert view.content == "# WeekPlan W49" and view.repo_url == "https://github.com/o/DS-my-strategy"
    client.personal_week_plan.assert_not_awaited()


@pytest.mark.parametrize("value, expected", [(None, True), ("1", True), ("true", True), ("0", False),
                                             ("false", False), ("off", False)])
def test_switch_values(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("PLANS_VIA_GATEWAY", raising=False)
    else:
        monkeypatch.setenv("PLANS_VIA_GATEWAY", value)
    assert pv.plans_via_gateway() is expected


# ---- neither plan screen reads GitHub itself


@pytest.mark.parametrize("path", ["states/common/plans.py", "handlers/strategist.py"])
def test_plan_screens_do_not_import_github_strategy(path):
    with open(os.path.join(REPO_ROOT, path), encoding="utf-8") as source:
        tree = ast.parse(source.read())
    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    modules |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert "clients.github_strategy" not in modules
    assert "helpers.plan_view" in modules
