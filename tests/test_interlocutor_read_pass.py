"""WP-262 F4 1b (DRAFT): read pass instead of the person's login, window permission, need_confirmation.

Covers engines.shared.interlocutor_client switches GATEWAY_READ_PASS / SECRETARY_PASS / BOT_WINDOW_KEY.
The gateway exchange and the agent call are doubled: no real HTTP.
"""

import logging
import os
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "000000000:AAFakeTokenForTests")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-fake-test-key")
os.environ.setdefault("DATABASE_URL", "[REDACTED-DATABASE-URL]localhost:5432/fake")
os.environ.setdefault("DEVELOPER_CHAT_ID", "123456")

from engines.shared import interlocutor_client as ic  # noqa: E402

CHAT = 424242
URL = "https://agent.test/v1/turn"
TOKEN = "person-login-token-never-to-agent"
PASS = "read-pass-value"
WINDOW_KEY = "window-key-secret"


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    monkeypatch.setenv("INTERLOCUTOR_URL", URL)
    for name in ("GATEWAY_READ_PASS", "SECRETARY_PASS", "BOT_WINDOW_KEY"):
        monkeypatch.delenv(name, raising=False)
    ic._pass_cache.clear()
    monkeypatch.setattr(ic, "_window_key_error_logged", False)
    yield
    ic._pass_cache.clear()


@pytest.fixture
def pass_on(monkeypatch):
    monkeypatch.setenv("GATEWAY_READ_PASS", "1")
    monkeypatch.setenv("BOT_WINDOW_KEY", WINDOW_KEY)


def _gateway(token=TOKEN):
    gateway = MagicMock()
    gateway.access_token_for = AsyncMock(return_value=token)
    gateway.is_connected = MagicMock(return_value=bool(token))
    return patch("clients.gateway_mcp.gateway_mcp", gateway)


class Agent:
    """Doubles for the agent call and the gateway exchange; remembers what was sent."""

    def __init__(self, reply=None, expires_in=900, gateway_error=None):
        self.reply = reply or {"outcome": "answer", "text": "ok"}
        self.expires_in = expires_in
        self.gateway_error = gateway_error
        self.agent_calls = []
        self.gateway_calls = []

    async def post_json(self, url, token, payload, timeout_s):
        self.agent_calls.append((url, token, payload))
        return self.reply

    async def gateway_post(self, url, token, window_key, payload):
        self.gateway_calls.append((url, token, window_key, payload))
        if self.gateway_error:
            raise self.gateway_error
        if url.endswith(ic.PASS_WINDOW_PERMISSION_PATH):
            return {"permission": "perm-1", "expires_at": time.time() + 60}
        return {"pass": PASS, "expires_at": time.time() + self.expires_in}

    def patches(self):
        return (
            patch.object(ic, "_post_json", self.post_json),
            patch.object(ic, "_gateway_post", self.gateway_post),
        )


async def _turn(agent, gateway_token=TOKEN):
    p1, p2 = agent.patches()
    with _gateway(gateway_token), p1, p2:
        return await ic.turn(CHAT, "q", None, "ru", "t1", send_history=False)


async def test_switch_off_sends_the_persons_token_unchanged():
    agent = Agent()
    result = await _turn(agent)
    assert result.kind == ic.KIND_ANSWER
    assert agent.agent_calls[0][1] == TOKEN
    assert agent.gateway_calls == []
    assert "window_permission" not in agent.agent_calls[0][2]


async def test_switch_on_sends_the_pass_not_the_token(pass_on):
    agent = Agent()
    result = await _turn(agent)
    assert result.kind == ic.KIND_ANSWER
    assert agent.agent_calls[0][1] == PASS
    url, token, window_key, body = agent.gateway_calls[0]
    assert url == "https://mcp.aisystant.com" + ic.PASS_READ_PATH  # origin of GATEWAY_MCP_URL
    assert token == TOKEN and window_key == WINDOW_KEY
    assert body == {"agent_id": ic.PASS_AGENT_ID}
    assert TOKEN not in repr(agent.agent_calls)


async def test_pass_is_cached_per_chat_and_refreshed_near_expiry(pass_on):
    agent = Agent()
    await _turn(agent)
    await _turn(agent)
    assert len(agent.gateway_calls) == 1  # second turn reused the pass
    # 30 s left is inside the 60 s margin: a new pass is requested
    ic._pass_cache[CHAT] = (PASS, time.time() + 30, ic._fingerprint(TOKEN))
    await _turn(agent)
    assert len(agent.gateway_calls) == 2
    # another chat does not share the pass
    p1, p2 = agent.patches()
    with _gateway(), p1, p2:
        await ic.turn(CHAT + 1, "q", None, "ru", "t2", send_history=False)
    assert len(agent.gateway_calls) == 3


@pytest.mark.parametrize("status", [401, 403])
async def test_login_rejected_by_the_gateway_is_no_pass(pass_on, status):
    agent = Agent(gateway_error=ic.HttpStatusError(status))
    result = await _turn(agent)
    assert result.kind == ic.KIND_NO_PASS
    assert agent.agent_calls == []


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_gateway_server_failure_is_retriable(pass_on, status):
    agent = Agent(gateway_error=ic.HttpStatusError(status))
    result = await _turn(agent)
    assert result.kind == ic.KIND_RETRIABLE
    assert agent.agent_calls == []


async def test_gateway_network_failure_is_retriable(pass_on):
    agent = Agent(gateway_error=aiohttp.ClientConnectionError("down"))
    assert (await _turn(agent)).kind == ic.KIND_RETRIABLE


async def test_missing_window_key_is_retriable_logged_once_and_token_never_sent(pass_on, monkeypatch, caplog):
    monkeypatch.setenv("BOT_WINDOW_KEY", "")
    agent = Agent()
    with caplog.at_level(logging.ERROR, logger=ic.logger.name):
        first = await _turn(agent)
        second = await _turn(agent)
    assert first.kind == ic.KIND_RETRIABLE and second.kind == ic.KIND_RETRIABLE
    assert agent.agent_calls == [] and agent.gateway_calls == []
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert TOKEN not in caplog.text


async def test_forget_uses_the_pass_too(pass_on):
    agent = Agent()
    seen = {}

    async def fake_delete(url, token, timeout_s):
        seen["token"] = token
        return {"outcome": "forgotten"}

    p1, p2 = agent.patches()
    with _gateway(), p1, p2, patch.object(ic, "_delete_json", fake_delete):
        assert await ic.forget(CHAT) == "forgotten"
    assert seen["token"] == PASS


async def test_forget_with_missing_window_key_does_not_send_the_token(pass_on, monkeypatch):
    monkeypatch.setenv("BOT_WINDOW_KEY", "")
    delete = AsyncMock()
    with _gateway(), patch.object(ic, "_delete_json", delete):
        assert await ic.forget(CHAT) == "failed"
    delete.assert_not_called()


async def test_secretary_pass_adds_window_permission(pass_on, monkeypatch):
    monkeypatch.setenv("SECRETARY_PASS", "1")
    agent = Agent()
    await _turn(agent)
    assert agent.agent_calls[0][2]["window_permission"] == "perm-1"
    urls = [call[0] for call in agent.gateway_calls]
    assert any(u.endswith(ic.PASS_WINDOW_PERMISSION_PATH) for u in urls)


async def test_secretary_pass_without_read_pass_does_nothing(monkeypatch):
    monkeypatch.setenv("SECRETARY_PASS", "1")
    monkeypatch.setenv("BOT_WINDOW_KEY", WINDOW_KEY)
    agent = Agent()
    await _turn(agent)
    assert agent.gateway_calls == []
    assert "window_permission" not in agent.agent_calls[0][2]
    assert agent.agent_calls[0][1] == TOKEN


async def test_turn_goes_on_without_permission_when_it_cannot_be_obtained(pass_on, monkeypatch):
    monkeypatch.setenv("SECRETARY_PASS", "1")
    agent = Agent()
    real = agent.gateway_post

    async def flaky(url, token, window_key, payload):
        if url.endswith(ic.PASS_WINDOW_PERMISSION_PATH):
            raise ic.HttpStatusError(500)
        return await real(url, token, window_key, payload)

    with _gateway(), patch.object(ic, "_post_json", agent.post_json), patch.object(ic, "_gateway_post", flaky):
        result = await ic.turn(CHAT, "q", None, "ru", "t1", send_history=False)
    assert result.kind == ic.KIND_ANSWER
    assert "window_permission" not in agent.agent_calls[0][2]


async def test_need_confirmation_is_classified_and_not_replaced(pass_on):
    reply = {
        "outcome": "need_confirmation",
        "text": "Подтвердите запись",
        "confirmation": {"id": "c1", "expires_at": 1, "url": "https://mcp.aisystant.com/confirm/c1"},
    }
    agent = Agent(reply=reply)
    result = await _turn(agent)
    assert result.kind == ic.KIND_NEED_CONFIRMATION
    assert result.data == reply
    assert ic.confirmation_text(reply) == "Подтвердите запись\nhttps://mcp.aisystant.com/confirm/c1"
    assert ic.confirmation_text({"text": "t", "confirmation": {"id": "c", "url": None}}) == "t"
    p1, p2 = agent.patches()
    with _gateway(), p1, p2:
        assert await ic.ask(CHAT, "q", None, "ru") == reply  # old path does not fall back either


async def test_need_confirmation_without_text_is_an_error(pass_on):
    agent = Agent(reply={"outcome": "need_confirmation", "text": " "})
    assert (await _turn(agent)).kind == ic.KIND_ERROR


# ---- review fixes


async def test_need_confirmation_is_an_error_when_the_read_pass_switch_is_off():
    reply = {"outcome": "need_confirmation", "text": "Подтвердите"}
    assert (await _turn(Agent(reply=reply))).kind == ic.KIND_ERROR


async def test_logout_clears_the_cached_pass(pass_on):
    agent = Agent()
    await _turn(agent)
    agent.agent_calls.clear()
    result = await _turn(agent, gateway_token=None)  # signed out
    assert result.kind == ic.KIND_NO_PASS
    assert agent.agent_calls == []
    assert CHAT not in ic._pass_cache


async def test_forget_pass_drops_the_cache_entry(pass_on):
    await _turn(Agent())
    assert CHAT in ic._pass_cache
    ic.forget_pass(CHAT)
    assert CHAT not in ic._pass_cache


async def test_account_switch_fetches_a_new_pass(pass_on):
    agent = Agent()
    await _turn(agent)
    await _turn(agent, gateway_token="another-account-login")
    assert len(agent.gateway_calls) == 2
    assert agent.gateway_calls[1][1] == "another-account-login"


async def test_refused_cached_pass_is_refreshed_once(pass_on):
    replies = [{"outcome": "need_login", "text": "войдите"}, {"outcome": "answer", "text": "ok"}]
    agent = Agent()

    async def post_json(url, token, payload, timeout_s):
        agent.agent_calls.append((url, token, payload))
        return replies.pop(0)

    ic._pass_cache[CHAT] = ("stale-pass", time.time() + 600, ic._fingerprint(TOKEN))
    with _gateway(), patch.object(ic, "_post_json", post_json), patch.object(ic, "_gateway_post", agent.gateway_post):
        result = await ic.turn(CHAT, "q", None, "ru", "t1", send_history=False)
    assert result.kind == ic.KIND_ANSWER
    assert [c[1] for c in agent.agent_calls] == ["stale-pass", PASS]
    assert len(agent.gateway_calls) == 1


async def test_fresh_pass_refused_is_not_retried(pass_on):
    agent = Agent(reply={"outcome": "need_login", "text": "войдите"})
    result = await _turn(agent)
    assert result.kind == ic.KIND_NO_PASS
    assert len(agent.agent_calls) == 1


async def test_cached_pass_lifetime_is_capped_and_cache_is_bounded(pass_on, monkeypatch):
    agent = Agent(expires_in=10 * 3600)
    await _turn(agent)
    assert ic._pass_cache[CHAT][1] <= time.time() + ic.PASS_MAX_LIFETIME_S + 1
    monkeypatch.setattr(ic, "PASS_CACHE_MAX", 3)
    for chat in range(1, 6):
        ic._store_pass(chat, "p", time.time() + 100, "fp")
    assert len(ic._pass_cache) == 3
    assert 5 in ic._pass_cache and 1 not in ic._pass_cache


async def test_non_https_gateway_origin_is_refused_and_token_not_sent(pass_on, monkeypatch):
    monkeypatch.setattr(ic, "_gateway_origin", lambda: "http://mcp.test")
    agent = Agent()
    result = await _turn(agent)
    assert result.kind == ic.KIND_RETRIABLE
    assert agent.gateway_calls == [] and agent.agent_calls == []


def test_confirmation_url_outside_the_gateway_path_is_dropped():
    for url in ("https://evil.test/confirm/1", "https://mcp.aisystant.com/other/1",
                "https://mcp.aisystant.com.evil.test/confirm/1", "javascript:alert(1)"):
        data = {"text": "t", "confirmation": {"id": "c", "url": url}}
        assert ic.confirmation_text(data) == "t"


def test_confirmation_text_is_returned_literally():
    data = {
        "text": "Сохранить [x](https://evil.test) в note_my_id <b>",
        "confirmation": {"id": "c", "url": "https://mcp.aisystant.com/confirm/a_b_c"},
    }
    assert ic.confirmation_text(data) == (
        "Сохранить [x](https://evil.test) в note_my_id <b>\nhttps://mcp.aisystant.com/confirm/a_b_c"
    )


async def test_consultation_sends_confirmation_as_plain_text(pass_on):
    from states.common.consultation import ConsultationState

    state = ConsultationState(bot=MagicMock(), db=MagicMock(), llm=MagicMock(), i18n=MagicMock())
    state.send = AsyncMock()
    state._keep_typing = MagicMock(return_value=MagicMock(cancel=MagicMock()))
    reply = {"outcome": "need_confirmation", "text": "Сохранить [x](https://evil.test) a_b"}
    agent = Agent(reply=reply)
    p1, p2 = agent.patches()
    with _gateway(), p1, p2, patch("db.queries.interlocutor_stats.bump", AsyncMock()):
        assert await state._answer_in_thread_mode(
            MagicMock(), CHAT, "q", {}, "ru", turn_ref="m1", notes=None
        ) is True
    sent = state.send.await_args_list[-1]
    assert sent.args[1] == "Сохранить [x](https://evil.test) a_b"
    assert "parse_mode" not in sent.kwargs and "reply_markup" not in sent.kwargs
