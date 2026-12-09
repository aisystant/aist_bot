"""WP-568 F30: channel mentions go only through the notification center."""

import hashlib
import hmac
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import channel_mention_delivery as delivery
from handlers import channels

ACCOUNT = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
OWNER = 74892489
# Same pattern as the center's release-request.ts RELEASE_KEY_RE.
CENTER_RELEASE_KEY = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


@pytest.mark.parametrize(
    ("value", "expected"),
    [("", None), ("abc", None), ("74892489", OWNER), (" 74892489 ", OWNER)],
)
def test_owner_chat_id_is_fail_closed(monkeypatch, value, expected):
    monkeypatch.setenv("CHANNEL_MENTIONS_OWNER_CHAT_ID", value)
    monkeypatch.setenv("DEVELOPER_CHAT_ID", "6280217333")
    assert delivery.owner_chat_id() == expected


def test_release_key_fits_the_center_and_is_unique_per_recipient():
    key = delivery.release_key(-1001234567890, 42, OWNER)
    assert CENTER_RELEASE_KEY.match(key)
    assert key != delivery.release_key(-1001234567890, 42, OWNER + 1)


def test_plain_title_and_body_drops_bold_markup():
    title, body = delivery.plain_title_and_body(
        "📩 Вас упомянули в <b>Клуб</b>\n\n👤 Автор: Анна\n💬 «привет»"
    )
    assert title == "📩 Вас упомянули в Клуб"
    assert body == "👤 Автор: Анна\n💬 «привет»"


def test_center_is_off_unless_enabled(monkeypatch):
    monkeypatch.delenv("NC_CHANNEL_MENTION_ENABLED", raising=False)
    assert delivery.MentionCenter.load() is None


def test_enabled_center_with_incomplete_config_refuses(monkeypatch):
    monkeypatch.setenv("NC_CHANNEL_MENTION_ENABLED", "true")
    monkeypatch.setenv("NC_CENTER_BASE_URL", "https://center.example")
    monkeypatch.setenv("NC_CHANNEL_MENTION_KEY_ID", "")
    with pytest.raises(delivery.MentionDeliveryError):
        delivery.MentionCenter.load()


def _mention_message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=-100777, title="Клуб"),
        message_id=42,
        text="@pilot привет",
        from_user=SimpleNamespace(first_name="Анна", last_name=None, username=None),
        reply_to_message=None,
    )


def _match():
    return SimpleNamespace(chat_id=OWNER, mention_type="username", monitor={"language": "ru"}, is_admin=False)


async def test_mention_is_submitted_to_the_center_not_sent(monkeypatch):
    center = SimpleNamespace(submit=AsyncMock(return_value="accepted"))
    monkeypatch.setattr(channels.MentionCenter, "load", classmethod(lambda cls: center))
    monkeypatch.setattr(channels, "account_for_chat", AsyncMock(return_value=ACCOUNT))

    await channels._send_simple_notification(_mention_message(), _match())

    account_id, key, title, body = center.submit.await_args.args
    assert account_id == ACCOUNT
    assert key == delivery.release_key(-100777, 42, OWNER)
    assert "<b>" not in title and "Клуб" in title
    assert "Анна" in body


@pytest.mark.parametrize("account", [None, ACCOUNT])
async def test_center_off_or_no_account_submits_nothing(monkeypatch, account):
    center = SimpleNamespace(submit=AsyncMock())
    monkeypatch.setattr(
        channels.MentionCenter, "load", classmethod(lambda cls: None if account else center)
    )
    monkeypatch.setattr(channels, "account_for_chat", AsyncMock(return_value=account))

    await channels._send_simple_notification(_mention_message(), _match())

    center.submit.assert_not_awaited()


async def test_without_owner_no_mention_is_logged_or_sent(monkeypatch):
    monkeypatch.delenv("CHANNEL_MENTIONS_OWNER_CHAT_ID", raising=False)
    monkeypatch.setattr(channels, "get_monitors_for_channel", AsyncMock(return_value=[{"x": 1}]))
    monkeypatch.setattr(channels, "detect_mentions", lambda message, monitors: [_match()])
    log_mention = AsyncMock()
    monkeypatch.setattr(channels, "log_mention", log_mention)
    send = AsyncMock()
    monkeypatch.setattr(channels, "_send_simple_notification", send)

    await channels._process_channel_message(_mention_message(), bot=None)

    log_mention.assert_not_awaited()
    send.assert_not_awaited()


def test_cut_counts_utf16_units_like_the_center():
    # Each astral emoji is two UTF-16 units: 150 emoji are 300 units, over the 200 limit.
    title, _ = delivery.plain_title_and_body("😀" * 150 + "\n\nbody")
    assert len(title.encode("utf-16-le")) // 2 <= 200
    assert title == "😀" * 100


class _FakeResponse:
    def __init__(self, status, payload):
        self.status, self._payload = status, payload

    async def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    calls: list = []
    reply = (201, {"release_id": "r1"})

    def __init__(self, *args, **kwargs):
        pass

    def post(self, url, data, headers, allow_redirects):
        _FakeSession.calls.append((url, data, headers))
        return _FakeResponse(*_FakeSession.reply)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


SECRET = b"k" * 32


@pytest.fixture
def center(monkeypatch):
    _FakeSession.calls = []
    monkeypatch.setattr(delivery.aiohttp, "ClientSession", _FakeSession)
    return delivery.MentionCenter("https://center.example", "nck_" + "a" * 16, SECRET)


async def test_submit_sends_the_signed_platform_release(center):
    assert await center.submit(ACCOUNT, "channel-mention:-1:2:3", "T", "B") == "accepted"
    url, raw, headers = _FakeSession.calls[0]
    assert url == "https://center.example/v1/releases"
    assert json.loads(raw) == {
        "account_id": ACCOUNT,
        "kind": "channel_mention",
        "release_key": "channel-mention:-1:2:3",
        "payload": {"title": "T", "body": "B"},
    }
    assert headers["X-NC-Key-Id"] == center.key_id
    signed = f"v1\n{center.key_id}\n{headers['X-NC-Timestamp']}\n".encode() + raw
    assert headers["X-NC-Signature"] == hmac.new(SECRET, signed, hashlib.sha256).hexdigest()


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        ((200, {"release_id": "r1", "status": "duplicate"}), "accepted"),
        ((409, {"error": "release_key_conflict"}), "release_key_conflict"),
        ((422, {"error": "not_subscribed"}), "not_subscribed"),
        ((422, {"error": "no_channel"}), "no_channel"),
    ],
)
async def test_submit_maps_final_answers(center, reply, outcome):
    _FakeSession.reply = reply
    assert await center.submit(ACCOUNT, "channel-mention:-1:2:3", "T", "B") == outcome


@pytest.mark.parametrize(
    "reply",
    [(429, {"error": "rate_limited"}), (500, {"error": "internal"}), (502, ValueError("not json"))],
)
async def test_submit_raises_on_transient_or_unknown_answers(center, reply):
    _FakeSession.reply = reply
    with pytest.raises(delivery.MentionDeliveryError):
        await center.submit(ACCOUNT, "channel-mention:-1:2:3", "T", "B")


async def test_mention_for_someone_else_than_the_owner_is_skipped(monkeypatch):
    monkeypatch.setenv("CHANNEL_MENTIONS_OWNER_CHAT_ID", str(OWNER + 1))
    monkeypatch.setattr(channels, "get_monitors_for_channel", AsyncMock(return_value=[{"x": 1}]))
    monkeypatch.setattr(channels, "detect_mentions", lambda message, monitors: [_match()])
    log_mention = AsyncMock()
    monkeypatch.setattr(channels, "log_mention", log_mention)

    await channels._process_channel_message(_mention_message(), bot=None)

    log_mention.assert_not_awaited()
