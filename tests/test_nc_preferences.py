"""WP-568 F19 E4b: the bot asks the Notification Center about switched-off nudge kinds.

The mirror logic runs against a temporary PostgreSQL server (PG_BIN locates the
binaries, as in test_wp5_f80.py); the center is a scripted fake.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from core import nc_preferences as ncp

CHAT = 4242
KIND = "engagement_reactivation"
ACCOUNT = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"


def _pg_bin() -> Path | None:
    configured = os.environ.get("PG_BIN")
    if configured:
        return Path(configured)
    found = shutil.which("initdb")
    return Path(found).parent if found else None


@pytest.fixture(scope="module")
def pg_dsn():
    binaries = _pg_bin()
    if binaries is None or not (binaries / "initdb").exists():
        pytest.skip("PostgreSQL server unavailable; set PG_BIN")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    with tempfile.TemporaryDirectory(prefix="nc-kind-", dir="/tmp") as temp:
        data = Path(temp) / "data"
        init = subprocess.run([str(binaries / "initdb"), "-D", str(data), "-A", "trust", "-U", "nc_test",
                               "--no-locale", "--encoding=UTF8"], capture_output=True, text=True, env=env, timeout=60)
        if init.returncode != 0:
            pytest.skip(f"initdb failed: {init.stderr[-300:]}")
        start = subprocess.run([str(binaries / "pg_ctl"), "-D", str(data), "-l", f"{temp}/pg.log", "-o",
                                f"-k {temp} -c listen_addresses='' -c fsync=off", "-w", "start"],
                               capture_output=True, text=True, env=env, timeout=60)
        assert start.returncode == 0, start.stderr
        try:
            yield f"postgresql://nc_test@/postgres?host={temp}"
        finally:
            subprocess.run([str(binaries / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "stop"],
                           capture_output=True, env=env, timeout=60)


@pytest.fixture
async def pool(pg_dsn, monkeypatch):
    pool = await asyncpg.create_pool(pg_dsn, min_size=1, max_size=3)
    await pool.execute("DROP SCHEMA IF EXISTS development CASCADE; CREATE SCHEMA development")
    migration = importlib.import_module("db.migrations.056_wp568_nc_kind_state")
    assert await migration.migrate_if_needed(pool) is True
    assert await migration.migrate_if_needed(pool) is False

    async def get_pool():
        return pool

    monkeypatch.setattr(ncp, "get_pool", get_pool)
    monkeypatch.setattr(ncp, "_linked_account", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(ncp, "_center_paused_until", 0.0)
    try:
        yield pool
    finally:
        await pool.close()


def center(state=None, disable=None):
    """A fake center: state/disable are a value, an exception, or a list of those."""
    def script(values):
        queue = list(values) if isinstance(values, list) else None

        async def call(*_args, **_kwargs):
            value = queue.pop(0) if queue is not None else values
            if isinstance(value, Exception):
                raise value
            return value
        return AsyncMock(side_effect=call)

    return SimpleNamespace(state=script(state), disable=script(disable))


async def mirror(pool, chat=CHAT, kind=KIND):
    return await pool.fetchrow("SELECT * FROM development.nc_kind_state WHERE chat_id = $1 AND kind = $2", chat, kind)


DOWN = ncp.KindCenterError("down")


async def test_center_answer_wins_and_is_mirrored(pool):
    assert await ncp.decide(CHAT, KIND, center(state="suppress")) == "suppress"
    row = await mirror(pool)
    assert (row["state"], row["source"], row["pending_sync"]) == ("suppress", "center", False)
    assert await ncp.decide(CHAT, KIND, center(state="allow")) == "allow"
    assert (await mirror(pool))["state"] == "allow"


async def test_center_down_keeps_known_refusal_and_allows_the_rest(pool):
    await ncp.decide(CHAT, KIND, center(state="suppress"))
    assert await ncp.decide(CHAT, KIND, center(state=DOWN)) == "suppress"
    assert await ncp.decide(CHAT + 1, KIND, center(state=DOWN)) == "allow"


async def test_non_pilot_kind_and_no_kind_never_ask(pool):
    fake = center(state="suppress")
    assert await ncp.decide(CHAT, "digest", fake) == "allow"
    assert await ncp.decide(CHAT, None, fake) == "allow"
    fake.state.assert_not_awaited()


async def test_press_while_center_down_holds_and_is_confirmed_later(pool):
    pressed = datetime.now(timezone.utc)
    assert await ncp.record_press(CHAT, KIND, pressed, center(disable=DOWN)) is None
    row = await mirror(pool)
    assert row["pending_sync"] and row["state"] == "suppress" and row["attempts"] == 1
    assert row["next_retry_at"] - datetime.now(timezone.utc) > timedelta(minutes=4)
    # Center back, it never heard of the press: "allow" must not undo it while the cooldown runs.
    up = center(state="allow", disable="applied")
    assert await ncp.decide(CHAT, KIND, up) == "suppress"
    up.disable.assert_not_awaited()
    await pool.execute("UPDATE development.nc_kind_state SET last_attempt_at = NOW() - INTERVAL '2 minutes'")
    assert await ncp.decide(CHAT, KIND, up) == "suppress"
    sent = up.disable.await_args.args
    assert sent[:3] == (ACCOUNT, KIND, row["pressed_at"])
    row = await mirror(pool)
    assert (row["pending_sync"], row["state"], row["source"]) == (False, "suppress", "button")


async def test_later_switch_on_elsewhere_wins_over_a_pending_press(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await pool.execute("UPDATE development.nc_kind_state SET last_attempt_at = NOW() - INTERVAL '2 minutes'")
    assert await ncp.decide(CHAT, KIND, center(state="allow", disable="superseded")) == "allow"
    assert await mirror(pool) is None


async def test_failed_immediate_resend_keeps_suppressing_and_retries_soon(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await pool.execute("UPDATE development.nc_kind_state SET last_attempt_at = NOW() - INTERVAL '2 minutes'")
    assert await ncp.decide(CHAT, KIND, center(state="allow", disable=DOWN)) == "suppress"
    row = await mirror(pool)
    assert row["pending_sync"] and row["attempts"] == 2
    assert row["next_retry_at"] - datetime.now(timezone.utc) < timedelta(minutes=2)


async def test_center_suppress_settles_a_pending_press_without_resending(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    fake = center(state="suppress")
    assert await ncp.decide(CHAT, KIND, fake) == "suppress"
    fake.disable.assert_not_awaited()
    assert (await mirror(pool))["pending_sync"] is False


async def test_center_answers_never_overwrite_a_pending_press(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await ncp._store_center_answer(CHAT, KIND, "allow", datetime.now(timezone.utc))
    row = await mirror(pool)
    assert row["pending_sync"] and row["state"] == "suppress"


async def test_a_stale_read_does_not_overwrite_a_press_settled_meanwhile(pool):
    asked_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable="applied")) == "applied"
    await ncp._store_center_answer(CHAT, KIND, "allow", asked_at)
    assert (await mirror(pool))["state"] == "suppress"


async def test_a_late_answer_for_an_old_press_never_touches_a_newer_press(pool):
    old_press = datetime.now(timezone.utc) - timedelta(minutes=10)
    await ncp.record_press(CHAT, KIND, old_press, center(disable=DOWN))
    new_press = datetime.now(timezone.utc)
    await ncp.record_press(CHAT, KIND, new_press, center(disable=DOWN))
    await ncp._settle(CHAT, KIND, old_press, "superseded")
    await ncp._note_failed_attempt(CHAT, KIND, old_press, 9, datetime.now(timezone.utc) + timedelta(hours=6))
    row = await mirror(pool)
    assert row["pending_sync"] and row["pressed_at"] == new_press and row["attempts"] == 1


async def test_config_and_rollout_refusals_are_retried_not_dropped(pool):
    for status in (401, 403, 404):
        refused = center(disable=ncp.KindCenterError(f"kind state Center answered {status}"))
        assert await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), refused) is None
        row = await mirror(pool)
        assert row["pending_sync"] and row["state"] == "suppress"


async def test_a_hung_center_is_asked_once_per_pause(pool):
    await ncp.decide(CHAT, KIND, center(state="suppress"))
    hung = center(state=DOWN)
    assert await ncp.decide(CHAT, KIND, hung) == "suppress"
    assert await ncp.decide(CHAT, KIND, hung) == "suppress"
    assert await ncp.decide(CHAT + 1, KIND, hung) == "allow"
    assert hung.state.await_count == 1


async def test_a_kind_the_key_does_not_hold_leaves_the_other_kinds_working(pool):
    assert await ncp.decide(CHAT, "onboarding_lifecycle", center(state=ncp.KindNotGranted("403"))) == "allow"
    assert await ncp.decide(CHAT, KIND, center(state="suppress")) == "suppress"


async def test_a_403_answer_is_told_apart_from_a_center_that_is_down(monkeypatch):
    class Response:
        status = 403

        async def json(self, content_type=None):
            return {"error": "kind_not_allowed"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(ncp.aiohttp.ClientSession, "post", lambda *_args, **_kwargs: Response())
    with pytest.raises(ncp.KindNotGranted):
        await ncp.KindCenter("https://center.test", "nck_" + "a" * 16, b"k" * 32).state(ACCOUNT, KIND)


async def test_one_broken_row_does_not_stall_the_sync_batch(pool, monkeypatch):
    for chat in (CHAT, CHAT + 1):
        await ncp.record_press(chat, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await pool.execute("UPDATE development.nc_kind_state SET next_retry_at = NOW() - INTERVAL '1 second'")
    monkeypatch.setattr(ncp, "_linked_account", AsyncMock(side_effect=[RuntimeError("persona db"), ACCOUNT]))
    assert await ncp.sync_pending(center(disable="applied")) == \
        {"settled": 1, "waiting": 0, "no_account": 0, "failed": 1}
    broken = await mirror(pool, chat=CHAT)
    assert broken["pending_sync"] and broken["next_retry_at"] > datetime.now(timezone.utc)


async def test_sync_backs_off_then_settles(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await pool.execute("UPDATE development.nc_kind_state SET next_retry_at = NOW() - INTERVAL '1 second'")
    assert await ncp.sync_pending(center(disable=DOWN)) == {"settled": 0, "waiting": 1, "no_account": 0, "failed": 0}
    row = await mirror(pool)
    assert row["attempts"] == 2
    assert timedelta(minutes=14) < row["next_retry_at"] - datetime.now(timezone.utc) <= timedelta(minutes=15)
    # Not due yet: nothing is sent.
    idle = center(disable="applied")
    assert await ncp.sync_pending(idle) == {"settled": 0, "waiting": 0, "no_account": 0, "failed": 0}
    idle.disable.assert_not_awaited()
    await pool.execute("UPDATE development.nc_kind_state SET next_retry_at = NOW() - INTERVAL '1 second'")
    assert await ncp.sync_pending(idle) == {"settled": 1, "waiting": 0, "no_account": 0, "failed": 0}
    assert (await mirror(pool))["pending_sync"] is False


async def test_malformed_press_is_kept_in_the_bot_and_critical_kind_is_dropped(pool):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable=DOWN))
    await pool.execute("UPDATE development.nc_kind_state SET next_retry_at = NOW() - INTERVAL '1 second'")
    rejected = center(disable=ncp.KindCenterRejected("400"))
    assert await ncp.sync_pending(rejected) == {"settled": 1, "waiting": 0, "no_account": 0, "failed": 0}
    row = await mirror(pool)
    assert (row["pending_sync"], row["state"]) == (False, "suppress")
    assert await ncp.decide(CHAT, KIND, center(state=DOWN)) == "suppress"
    await pool.execute("DELETE FROM development.nc_kind_state")
    assert await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), center(disable="not_disableable")) \
        == "not_disableable"
    assert await mirror(pool) is None


async def test_press_older_than_a_week_alerts_once(pool, caplog):
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc) - timedelta(days=8), center(disable=DOWN))
    for _ in range(2):
        await pool.execute("UPDATE development.nc_kind_state SET next_retry_at = NOW() - INTERVAL '1 second'")
        await ncp.sync_pending(center(disable=DOWN))
    alerts = [r for r in caplog.records if "over 7 days" in r.getMessage()]
    assert len(alerts) == 1
    assert (await mirror(pool))["pending_sync"] is True


async def test_no_account_follows_the_press_only(pool, monkeypatch):
    monkeypatch.setattr(ncp, "_linked_account", AsyncMock(return_value=None))
    fake = center(state="suppress", disable="applied")
    assert await ncp.decide(CHAT, KIND, fake) == "allow"
    assert await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc), fake) is None
    assert await ncp.decide(CHAT, KIND, fake) == "suppress"
    fake.state.assert_not_awaited()
    fake.disable.assert_not_awaited()


async def test_press_holds_while_the_check_is_off_and_reaches_the_center_later(pool, monkeypatch):
    monkeypatch.delenv("NC_KIND_STATE_ENABLED", raising=False)
    assert await ncp.decide(CHAT, KIND) == "allow"  # no press: messages go as before
    pressed_at = datetime.now(timezone.utc)
    assert await ncp.record_press(CHAT, KIND, pressed_at) is None
    assert await ncp.decide(CHAT, KIND) == "suppress"
    assert await ncp.decide(CHAT, "practice_rhythm") == "allow"  # only the pressed kind stops
    assert await ncp.decide(CHAT + 1, KIND) == "allow"

    back_on = center(disable="applied")
    assert (await ncp.sync_pending(back_on))["settled"] == 1
    back_on.disable.assert_awaited_once()
    assert back_on.disable.await_args.args[2] == pressed_at
    assert (await mirror(pool))["pending_sync"] is False


async def test_missing_mirror_table_while_the_check_is_off_allows_and_logs_once(pool, monkeypatch, caplog):
    monkeypatch.delenv("NC_KIND_STATE_ENABLED", raising=False)
    monkeypatch.setattr(ncp, "_missing_table_logged", False)
    await pool.execute("DROP TABLE development.nc_kind_state")
    with caplog.at_level("WARNING", logger=ncp.logger.name):
        assert await ncp.decide(CHAT, KIND) == "allow"
        assert await ncp.decide(CHAT, KIND) == "allow"
    assert [(r.levelname, "migration 056" in r.getMessage()) for r in caplog.records] == [("WARNING", True)]


async def test_switched_off_kind_leaves_the_day_to_the_next_one_while_the_check_is_off(pool, monkeypatch):
    monkeypatch.delenv("NC_KIND_STATE_ENABLED", raising=False)
    await ncp.record_press(CHAT, KIND, datetime.now(timezone.utc))
    first, second = {"rule_id": "a"}, {"rule_id": "b"}
    kinds = {"a": KIND, "b": "practice_rhythm"}
    assert await ncp.drop_switched_off(CHAT, [first, second], kinds.get) == [second]


async def test_decide_or_allow_never_loses_a_message(monkeypatch):
    monkeypatch.setattr(ncp, "decide", AsyncMock(side_effect=asyncpg.UndefinedTableError("no table")))
    assert await ncp.decide_or_allow(CHAT, KIND) == "allow"


def test_load_center_is_off_unless_enabled_and_complete(monkeypatch):
    monkeypatch.delenv("NC_KIND_STATE_ENABLED", raising=False)
    assert ncp.load_center() is None
    monkeypatch.setenv("NC_KIND_STATE_ENABLED", "true")
    monkeypatch.setenv("NC_CENTER_BASE_URL", "http://insecure.example")
    assert ncp.load_center() is None
    monkeypatch.setenv("NC_CENTER_BASE_URL", "https://center.example/")
    monkeypatch.setenv("NC_KIND_STATE_KEY_ID", "nck_" + "a" * 20)
    monkeypatch.setenv("NC_KIND_STATE_SECRET", "A" * 43)
    loaded = ncp.load_center()
    assert loaded is not None and loaded.base_url == "https://center.example"


# ─────────────────────────────────────────────────────────────────────────────
# Producer, enqueue and send paths (no database)
# ─────────────────────────────────────────────────────────────────────────────

def test_producer_tags_pilot_kinds_and_adds_the_button_only_with_a_label():
    from core.nudge_producer import produce

    nudge = {"rule_id": "inactivity_3d", "nudge_key": "nudge_inactivity"}
    plain, = produce([nudge], CHAT, {"nudge_inactivity": "Hi"}, active_today=False, first_use_connect_full=False)
    assert plain.payload["nc_kind"] == KIND and "actions" not in plain.payload
    muted, = produce([nudge], CHAT, {"nudge_inactivity": "Hi"}, active_today=False,
                     first_use_connect_full=False, mute_label="Mute")
    assert muted.payload["actions"] == [{"label": "Mute", "action": "ncm:" + KIND}]
    offer = {"rule_id": "onboarder_gap", "nudge_key": "nudge_onboarder_gap_x2"}
    onboarding, = produce([offer], CHAT, {"nudge_onboarder_gap_x2": "Hi"}, active_today=False,
                          first_use_connect_full=False, mute_label="Mute")
    assert onboarding.payload["nc_kind"] == "onboarding_lifecycle"
    assert [a["action"] for a in onboarding.payload["actions"]] == ["onboarder_start", "ncm:onboarding_lifecycle"]
    other = {"rule_id": "diagnost_bottleneck", "nudge_key": "nudge_bottleneck_cp_int"}
    out, = produce([other], CHAT, {"nudge_bottleneck_cp_int": "Hi"}, active_today=False,
                   first_use_connect_full=False, mute_label="Mute")
    assert "nc_kind" not in out.payload and "actions" not in out.payload


def test_every_pilot_kind_has_its_own_title_in_the_reply_to_a_mute_press():
    from i18n import t

    for lang in ("ru", "en", "es", "fr", "zh"):
        titles = {t(f"notification_center.kind_title.{kind}", lang) for kind in ncp.PILOT_KINDS}
        assert len(titles) == len(ncp.PILOT_KINDS) and not any("kind_title" in title for title in titles)


class _FakeConn:
    def __init__(self):
        self.executed = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    def transaction(self):
        @asynccontextmanager
        async def tx():
            yield
        return tx()


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        @asynccontextmanager
        async def acquired():
            yield conn
        return acquired()


async def test_enqueue_records_kind_disabled_and_does_not_queue(monkeypatch):
    from core import nudge_delivery as nd

    conn = _FakeConn()

    async def get_pool():
        return _FakePool(conn)

    recorded = AsyncMock(return_value={"status": "suppressed"})
    monkeypatch.setattr(nd, "get_pool", get_pool)
    monkeypatch.setattr(nd, "decide_or_allow", AsyncMock(return_value="suppress"))
    monkeypatch.setattr(nd, "_record_suppressed", recorded)
    monkeypatch.setitem(nd.NUDGE_TYPE_CONFIG, "nudge_inactivity",
                        nd.NudgeTypeConfig("nudge_inactivity", 3, nd.ClassCap.CLASS_CAPPED))
    candidate = nd.NudgeCandidate(CHAT, "nudge_inactivity", {"text": "Hi", "nc_kind": KIND}, "nudge:k", 4)
    result = await nd._try_enqueue_one(CHAT, candidate)
    assert (result.enqueued, result.reason) == (False, "kind_disabled")
    args = recorded.await_args.args
    assert args[1:3] == (CHAT, "capped") and args[-1] == "kind_disabled"
    assert not any("INSERT INTO development.notification_queue" in sql for sql, _ in conn.executed)


async def test_marathon_reminders_follow_the_center_and_go_on_until_the_kind_is_granted(pool):
    kind = ncp.MARATHON_REMINDERS
    assert await ncp.decide(CHAT, kind, center(state=ncp.KindNotGranted("403"))) == "allow"
    assert await ncp.decide(CHAT, kind, center(state=DOWN)) == "allow"
    ncp._center_paused_until = 0.0
    assert await ncp.decide(CHAT, kind, center(state="suppress")) == "suppress"
    assert await ncp.decide(CHAT, kind, center(state=ncp.KindNotGranted("403"))) == "suppress"
    assert await ncp.decide(CHAT, kind, center(state="allow")) == "allow"


@pytest.mark.parametrize("answer,status,rows", [("suppress", "suppressed", 0), ("allow", "queued", 1)])
async def test_shared_queue_takes_a_message_only_while_its_kind_is_on(monkeypatch, answer, status, rows):
    from core import notification_service as ns

    class Conn(_FakeConn):
        inserted = 0

        async def fetchval(self, sql, *args):
            return False if "bot_blocked" in sql else 0

        async def fetchrow(self, sql, *args):
            if "INSERT INTO development.notification_queue" not in sql:
                return None
            self.inserted += 1
            return {"id": 1}

    conn = Conn()

    async def get_pool():
        return _FakePool(conn)

    decide = AsyncMock(return_value=answer)
    monkeypatch.setattr(ncp, "decide_or_allow", decide)
    monkeypatch.setattr(ns, "get_pool", get_pool)
    spec = {"text": "Hi", "nc_kind": ncp.MARATHON_REMINDERS}
    result = await ns.enqueue(CHAT, ns.CLASS_CAPPED, spec)
    assert (result["status"], conn.inserted) == (status, rows)
    assert answer == "allow" or result["reason"] == "kind_disabled"
    decide.assert_awaited_once_with(CHAT, ncp.MARATHON_REMINDERS)


async def test_send_time_check_stops_a_queued_row(monkeypatch):
    from core import notification_service as ns

    monkeypatch.setattr(ncp, "decide_or_allow", AsyncMock(return_value="suppress"))
    statuses = []

    async def set_status(_conn, queue_id, status, reason):
        statuses.append((queue_id, status, reason))

    monkeypatch.setattr(ns, "_set_status", set_status)
    deliver = AsyncMock()
    row = {"id": 7, "payload": {"text": "Hi", "nc_kind": KIND}, "chat_id": CHAT,
           "notification_class": "capped", "journal_key": None, "journal_type": "nudge",
           "attempts": 0, "priority": 4}
    assert await ns._deliver_row_unguarded(object(), row, deliver) == "suppressed"
    assert statuses == [(7, "suppressed", "kind_disabled")]
    deliver.assert_not_awaited()


async def test_dev_check_command_shows_center_answers_and_sends_the_real_button(monkeypatch):
    from handlers import dev

    monkeypatch.setenv("DEVELOPER_CHAT_ID", str(CHAT))
    monkeypatch.setattr(ncp, "load_center", lambda: object())
    answers = {"engagement_reactivation": "allow", "practice_rhythm": "suppress", "recognition_progress": "allow",
               "onboarding_lifecycle": "allow", "marathon_reminders": "allow"}

    async def decide(_chat, kind, center=None):
        return answers[kind]

    monkeypatch.setattr(ncp, "decide", decide)
    sent = []

    async def answer(text, **kwargs):
        sent.append((text, kwargs))

    message = SimpleNamespace(chat=SimpleNamespace(id=CHAT), answer=answer)
    await dev.cmd_nc_kind_test(message)
    assert "practice_rhythm: suppress" in sent[0][0] and "engagement_reactivation: allow" in sent[0][0]
    button = sent[1][1]["reply_markup"].inline_keyboard[0][0]
    assert button.callback_data == "ncm:practice_rhythm" and button.text

    sent.clear()
    await dev.cmd_nc_kind_test(SimpleNamespace(chat=SimpleNamespace(id=CHAT + 1), answer=answer))
    assert sent == []  # not a developer: no reply, as for every developer command


async def test_nudge_test_error_text_cannot_break_the_telegram_message(monkeypatch):
    from handlers import dev

    monkeypatch.setenv("DEVELOPER_CHAT_ID", str(CHAT))
    import core.scheduler as scheduler

    monkeypatch.setattr(scheduler, "send_engagement_nudges",
                        AsyncMock(side_effect=TypeError("Token is invalid! It must be 'str' type instead of <class 'NoneType'> type.")))
    sent = []

    async def answer(text, **kwargs):
        sent.append(text)

    await dev.cmd_nudge_test(SimpleNamespace(chat=SimpleNamespace(id=CHAT), answer=answer))
    assert "&lt;class &#x27;NoneType&#x27;&gt;" in sent[-1] and "<class" not in sent[-1]


@pytest.mark.parametrize("outcome,account,expected", [
    (None, None, "/link"),
    (None, ACCOUNT, "настройках"),
    ("applied", None, "настройках"),
    (None, OSError("down"), "настройках"),
])
async def test_reply_to_a_press_offers_only_a_way_back_that_works(monkeypatch, outcome, account, expected):
    from handlers import callbacks

    lookup = AsyncMock(side_effect=account) if isinstance(account, Exception) else AsyncMock(return_value=account)
    monkeypatch.setattr(ncp, "_linked_account", lookup)
    monkeypatch.setattr(ncp, "record_press", AsyncMock(return_value=outcome))
    monkeypatch.setattr(callbacks, "get_intern", AsyncMock(return_value={"language": "ru"}))
    message = SimpleNamespace(chat=SimpleNamespace(id=CHAT), answer=AsyncMock(), edit_reply_markup=AsyncMock())
    await callbacks.cb_nc_mute_kind(SimpleNamespace(data="ncm:" + KIND, message=message, answer=AsyncMock()))
    (text,), _ = message.answer.await_args
    assert "Возвращение к работе" in text and expected in text
