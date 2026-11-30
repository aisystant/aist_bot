"""WP-262 wave 0, defect I-6: the person's time zone reaches the platform agent.

Covers the profile projection (db.queries.users._row_to_dict), the POST /v1/turn payload
(engines.shared.interlocutor_client) and both consultation call paths, including the retry.
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://fake:fake@localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

from db.queries.users import _row_to_dict  # noqa: E402
from engines.shared import interlocutor_client as ic  # noqa: E402
from states.common.consultation import ConsultationState  # noqa: E402

OWNER = 424242
URL = "https://agent.test/v1/turn"
ZONE = "Asia/Nicosia"


@pytest.fixture
def agent_on(monkeypatch):
    monkeypatch.setenv("INTERLOCUTOR_URL", URL)


@pytest.fixture(autouse=True)
def no_real_sleep_or_db():
    with patch.object(ic, "RETRY_PAUSE_S", 0), patch("db.queries.interlocutor_stats.bump", AsyncMock()):
        yield


def _patch_pass():
    gateway = MagicMock()
    gateway.access_token_for = AsyncMock(return_value="pass")
    gateway.is_connected = MagicMock(return_value=True)
    return patch("clients.gateway_mcp.gateway_mcp", gateway)


async def _payload_of(**turn_kwargs):
    seen = {}

    async def fake_post(url, token, payload, timeout_s):
        seen.update(payload)
        return {"outcome": "answer", "text": "ok"}

    with _patch_pass(), patch.object(ic, "_post_json", fake_post):
        await ic.turn(OWNER, "q", None, "ru", "t1", send_history=False, **turn_kwargs)
    return seen


def test_profile_projection_keeps_the_time_zone():
    assert _row_to_dict({"chat_id": OWNER, "timezone": ZONE})["timezone"] == ZONE
    assert _row_to_dict({"chat_id": OWNER, "timezone": None})["timezone"] is None
    assert _row_to_dict({"chat_id": OWNER})["timezone"] is None


async def test_payload_carries_the_time_zone_when_the_profile_has_one(agent_on):
    payload = await _payload_of(timezone=ZONE)
    assert payload["timezone"] == ZONE
    assert payload["language"] == "ru"  # sent alongside the language, nothing else changes


@pytest.mark.parametrize("zone", [None, "", "   "])
async def test_payload_has_no_time_zone_field_when_the_profile_has_none(agent_on, zone):
    payload = await _payload_of(timezone=zone)
    assert "timezone" not in payload  # never null: an old agent would reject the unknown field anyway
    assert payload["text"] == "q"


async def test_payload_has_no_time_zone_field_by_default(agent_on):
    assert "timezone" not in await _payload_of()


async def test_ask_forwards_the_time_zone(agent_on):
    seen = {}

    async def fake_post(url, token, payload, timeout_s):
        seen.update(payload)
        return {"outcome": "answer", "text": "ok"}

    with _patch_pass(), patch.object(ic, "_post_json", fake_post):
        await ic.ask(OWNER, "q", None, "ru", timezone=ZONE)
    assert seen["timezone"] == ZONE


def make_state():
    state = ConsultationState(bot=MagicMock(), db=MagicMock(), llm=MagicMock(), i18n=MagicMock())
    state.send = AsyncMock()
    state._keep_typing = MagicMock(return_value=MagicMock(cancel=MagicMock()))
    state._save_session_context = AsyncMock()
    state._get_mode = MagicMock(return_value="marathon")
    return state


async def test_thread_mode_sends_the_profile_zone_on_the_call_and_on_the_retry(agent_on, monkeypatch):
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")
    turn = AsyncMock(side_effect=[
        ic.TurnResult(ic.KIND_RETRIABLE, None, 5),
        ic.TurnResult(ic.KIND_ANSWER, {"outcome": "answer", "text": "ответ"}, 5),
    ])
    with patch.object(ic, "turn", turn), patch("db.queries.activity.record_active_day", AsyncMock()):
        handled = await make_state()._answer_via_interlocutor(
            {"chat_id": OWNER, "timezone": ZONE}, OWNER, "вопрос", {}, "ru", paid_access=True, turn_ref="m1",
        )
        await asyncio.sleep(0)
    assert handled is True
    assert [call.kwargs["timezone"] for call in turn.await_args_list] == [ZONE, ZONE]


async def test_old_agent_call_sends_the_zone_of_a_profile_object(agent_on, monkeypatch):
    monkeypatch.delenv("INTERLOCUTOR_THREAD_MODE", raising=False)
    ask = AsyncMock(return_value={"outcome": "answer", "text": "ответ"})
    with patch.object(ic, "ask", ask), patch("db.queries.activity.record_active_day", AsyncMock()):
        await make_state()._answer_via_interlocutor(
            SimpleNamespace(chat_id=OWNER, timezone=ZONE), OWNER, "вопрос", {}, "ru", paid_access=True,
        )
        await asyncio.sleep(0)
    assert ask.await_args.kwargs["timezone"] == ZONE


async def test_profile_without_a_zone_passes_none(agent_on, monkeypatch):
    monkeypatch.setenv("INTERLOCUTOR_THREAD_MODE", "1")
    turn = AsyncMock(return_value=ic.TurnResult(ic.KIND_ANSWER, {"outcome": "answer", "text": "ответ"}, 5))
    with patch.object(ic, "turn", turn), patch("db.queries.activity.record_active_day", AsyncMock()):
        await make_state()._answer_via_interlocutor(
            SimpleNamespace(), OWNER, "вопрос", {}, "ru", paid_access=True, turn_ref="m2",
        )
        await asyncio.sleep(0)
    assert turn.await_args.kwargs["timezone"] is None
