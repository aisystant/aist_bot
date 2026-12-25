"""
Tests for db/queries/profile.py — OPTIONAL_CHAT_TABLES used by delete_all_user_data().

No live DB required: validates the table/column identifiers statically, the
same way asyncpg would reject them at execute() time if malformed.

Run: python3 -m pytest tests/test_delete_all_user_data_tables.py -v
"""

import asyncio
import inspect
import logging
import os
import sys

import asyncpg
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db.connection as db_connection
from db.queries import profile as profile_queries
from db.queries.profile import (
    IncompleteUserDataDeletion,
    OPTIONAL_CHAT_TABLES,
    _delete_tolerant,
    delete_all_user_data,
)
from db.sql_helpers import delete_from


def test_every_entry_builds_valid_sql():
    for table, column in OPTIONAL_CHAT_TABLES:
        sql = delete_from(f"public.{table}", f"{column} = $1")
        assert sql == f"DELETE FROM public.{table} WHERE {column} = $1"


def test_dynamic_sql_rejects_unqualified_tables():
    with pytest.raises(ValueError, match="Invalid qualified SQL identifier"):
        delete_from("training_setting", "chat_id = $1")


def test_no_duplicate_tables():
    tables = [table for table, _column in OPTIONAL_CHAT_TABLES]
    assert len(tables) == len(set(tables))


def test_community_members_filters_by_telegram_id_not_chat_id():
    """community_members.chat_id is the GROUP chat (db/queries/workshop.py:
    log_community_join/get_community_stats), not the member's own id — the
    member is telegram_id. Filtering by chat_id=<own id> matches zero rows
    (Telegram group ids are negative, user ids positive): a silent no-op
    that leaves the member's row (username, first_name) undeleted."""
    mapping = dict(OPTIONAL_CHAT_TABLES)
    assert mapping['community_members'] == 'telegram_id'


def test_channel_monitors_is_in_optional_block_not_core_transaction():
    """Regression test for the 2026-08-07 prod incident: delete_all_user_data
    crashed for every user with asyncpg.exceptions.UndefinedTableError on
    channel_monitors (legacy, main pool — migrated to channel_monitor,
    singular, publication pool, WP-253; the main-pool table doesn't exist).

    First fix attempt wrapped the DELETE in its own try/except *inside* the
    core transaction (kept there under the belief that a live FK on
    public.users(id) required deleting it before users). Cold-context review
    caught that this doesn't work: PostgreSQL marks the whole transaction
    aborted server-side after the first error, so the very next (unguarded)
    statement in the same transaction — daily_activity_marker — would raise
    asyncpg.exceptions.InFailedSQLTransactionError and crash the function
    exactly the same way, just under a different exception name. Verified
    empirically against a live Postgres 16 + asyncpg instance.

    A dead table holds no FK on anything, so the original "must stay in the
    core transaction for FK ordering" premise was false to begin with —
    OPTIONAL_CHAT_TABLES (separate connection, autocommit per statement,
    one table's failure can't abort another) is the correct home, same as
    the other 18 legacy/migrated tables already there."""
    tables = [table for table, _column in OPTIONAL_CHAT_TABLES]
    assert 'channel_monitors' in tables
    assert dict(OPTIONAL_CHAT_TABLES)['channel_monitors'] == 'chat_id'

    # Confirm it is NOT also duplicated inside delete_all_user_data's core
    # transaction (the bug this test guards against).
    source = inspect.getsource(delete_all_user_data)
    core_transaction_source = source.split("async with conn.transaction():")[1]
    assert "'channel_monitors'" not in core_transaction_source


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False  # never suppress — same contract as a real SAVEPOINT


class _FakeConn:
    """Minimal conn.execute()/conn.transaction() double for _delete_tolerant.
    raises is the exception instance execute() should raise, or None for success."""

    def __init__(self, raises=None, delete_count=3):
        self.raises = raises
        self.delete_count = delete_count

    def transaction(self):
        return _FakeTransaction()

    async def execute(self, sql, chat_id):
        if self.raises:
            raise self.raises
        return f"DELETE {self.delete_count}"


def test_delete_tolerant_swallows_undefined_table_error():
    """Regression test for the 2026-08-07 17:04 МСК prod incident:
    delete_all_user_data crashed on development.daily_activity_marker right
    after channel_monitors got fixed the same morning — the exact failure
    mode _delete_tolerant exists to prevent."""
    conn = _FakeConn(raises=asyncpg.exceptions.UndefinedTableError('relation "x" does not exist'))
    result = asyncio.run(_delete_tolerant(conn, "DELETE FROM x WHERE chat_id = $1", 1, "x"))
    assert result == 0


def test_delete_tolerant_reraises_other_errors():
    """Agreed with Codex in peer session 2026-08-07-09: swallowing anything
    beyond UndefinedTableError would let a real failure (permissions, FK
    violation, timeout) report a false 'deleted' — worse than an honest crash."""
    conn = _FakeConn(raises=asyncpg.exceptions.InsufficientPrivilegeError("permission denied"))
    with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
        asyncio.run(_delete_tolerant(conn, "DELETE FROM x WHERE chat_id = $1", 1, "x"))


def test_delete_tolerant_returns_parsed_count_on_success():
    conn = _FakeConn(delete_count=5)
    result = asyncio.run(_delete_tolerant(conn, "DELETE FROM x WHERE chat_id = $1", 1, "x"))
    assert result == 5


class _FakeConnTracksTransaction(_FakeConn):
    """Same double as _FakeConn, plus a counter for how many times
    conn.transaction() (the SAVEPOINT) was actually opened."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.transaction_calls = 0

    def transaction(self):
        self.transaction_calls += 1
        return super().transaction()


def test_delete_tolerant_uses_a_savepoint_not_a_bare_execute():
    """Regression guard for a gap an independent review found (2026-08-07,
    session 2026-08-07-09): the tests above only check catch/re-raise
    behavior and stay green even if the nested `async with
    conn.transaction()` (the actual SAVEPOINT) is deleted from
    _delete_tolerant — which reproduces the original prod crash
    (InFailedSQLTransactionError on the next statement in the outer
    transaction), reproduced empirically against real Postgres 16 by the
    reviewer. A bare conn.execute() without the SAVEPOINT would pass every
    other test in this file; only this one catches that specific mutation."""
    conn = _FakeConnTracksTransaction()
    asyncio.run(_delete_tolerant(conn, "DELETE FROM x WHERE chat_id = $1", 1, "x"))
    assert conn.transaction_calls == 1


def test_remaining_transaction_tables_use_delete_tolerant():
    """The 6 tables identified as the same-class risk as channel_monitors
    (bug-2026-08-07-delete-transaction-remaining-unguarded-tables.md) must
    all go through _delete_tolerant, not a bare conn.execute(). The first 3
    share a loop (generic `result[table]` assignment); the other 3 are
    named individually — checked in their actual source shape, not a single
    templated string."""
    source = inspect.getsource(delete_all_user_data)
    assert "for table in ('reminders', 'feedback_reports', 'subscriptions')" in source
    assert "result[table] = await _delete_tolerant" in source
    for key in ('service_usage', 'user_events', 'daily_activity_marker'):
        assert f"result['{key}'] = await _delete_tolerant" in source


def test_user_state_and_users_deletes_are_not_tolerant():
    """Identity deletion must not swallow errors (see _delete_tolerant
    docstring) — a failed DELETE here has to abort the whole operation, not
    silently report a false 'deleted'."""
    source = inspect.getsource(delete_all_user_data)
    assert "result['user_state'] = _parse_delete_count(deleted)" in source
    assert "result['user_state'] = await _delete_tolerant" not in source
    assert "result['users'] = _parse_delete_count(deleted)" in source
    assert "result['users'] = await _delete_tolerant" not in source


def test_daily_activity_marker_deleted_after_user_state():
    """Lock order must match record_active_day() (db/queries/activity.py)
    and _reset_stats() (states/utilities/mydata.py): user_state before
    daily_activity_marker, else a concurrent delete_all_user_data + activity
    write for the same chat_id can deadlock (WP-7 Ф48). Exact SQL fragment
    positions, not generic substring search — table names also appear in
    comments earlier in the function."""
    source = inspect.getsource(delete_all_user_data)
    user_state_pos = source.index("DELETE FROM development.user_state WHERE chat_id = $1")
    marker_pos = source.index("DELETE FROM development.daily_activity_marker WHERE chat_id = $1")
    assert user_state_pos < marker_pos


def test_cross_pool_tables_keyed_by_account_id_not_chat_id():
    """subscription.contract, indicators.calculated_profile and
    rewards.point_balances key by the Ory account UUID (core/access.py,
    core/tier_detector.py, db/queries/rewards.py) — not by chat_id. account_id
    is a uuid column; binding a plain int chat_id to it raises at the asyncpg
    parameter-encoding step, so a chat_id-based DELETE would always no-op
    silently (caught, logged as a warning, reported as 0 rows) — the same
    failure shape as the community_members bug above, confirmed live in a
    peer-session code review with Kimi 2026-08-06 (session
    2026-08-06-16-aist-bot-delete-bugs)."""
    source = inspect.getsource(delete_all_user_data)
    assert "DELETE FROM public.contract WHERE account_id = $1" in source
    assert "DELETE FROM public.calculated_profile WHERE account_id = $1::uuid" in source
    # WP-547 cutover (2026-09-01): points_redeemer lost direct DELETE on
    # point_balances — erasure now goes through the SECURITY DEFINER
    # erase_account_balance() (migration 041), still keyed by account_id.
    assert "SELECT public.erase_account_balance($1::uuid)" in source
    # WP-554 gap (found 2026-09-02, WP-417 Ф-cutover-scope): learning.cp_assessments
    # (стадия развития, db/queries/cp_assessment.py) was entirely missing from this
    # function — the WP-554 PII map had it nowhere, confirmed by direct code read.
    assert "DELETE FROM learning.cp_assessments WHERE account_id = $1::uuid" in source


def test_cp_assessments_deletion_is_gated_by_account_id():
    """Same failure shape as the other account-id legs above: without a verified
    account_id there is nothing to key the DELETE on, so the leg must report 0
    rather than skip binding entirely (which would raise at the asyncpg parameter
    step, same class of bug this file already guards against)."""
    source = inspect.getsource(delete_all_user_data)
    delete_idx = source.index("DELETE FROM learning.cp_assessments")
    # the nearest 'if account_id:' before this DELETE is the one gating it (not a
    # stray one belonging to an earlier unrelated block further up the function)
    guard_idx = source.rindex("if account_id:", 0, delete_idx)
    gated_block = source[guard_idx:delete_idx]
    assert "get_learning_pool" in gated_block
    assert "result['learning_cp_assessments'] = 0" in source


def test_club_account_keyed_by_chat_id_directly():
    """club_account (community pool) is the WP-253 successor of discourse_accounts
    (main pool, in OPTIONAL_CHAT_TABLES above) and — unlike the three tables in
    test_cross_pool_tables_keyed_by_account_id_not_chat_id — keys by chat_id
    directly, no account_id resolution needed (db/queries/discourse.py)."""
    source = inspect.getsource(delete_all_user_data)
    assert "DELETE FROM public.club_account WHERE chat_id = $1" in source


def test_wp253_migrated_pools_not_missed():
    """discourse_accounts/published_posts/scheduled_publications/conversion_events/
    training_settings/training_children/training_progress/training_attempts all have
    WP-253 successor tables in dedicated pools (publication/lead/reference/learning) —
    found by a cold-context code review that caught what both the writer and Kimi
    missed in the peer session: a live child's name (training_child) surviving
    "delete all my data". Confirmed against db/queries/conversion.py,
    db/queries/training.py and db/queries/discourse.py module docstrings."""
    source = inspect.getsource(delete_all_user_data)
    assert "DELETE FROM public.published_post WHERE chat_id = $1" in source
    assert "DELETE FROM public.scheduled_post WHERE chat_id = $1" in source
    assert "DELETE FROM public.conversion_event WHERE chat_id = $1" in source
    assert "DELETE FROM public.training_setting WHERE chat_id = $1" in source
    assert "DELETE FROM public.training_child WHERE chat_id = $1" in source
    assert "'public.' + table" in source
    assert "'training_progress', 'training_attempt'" in source


def test_learning_pool_loop_uses_public_schema_not_learning():
    """Regression test for a 2026-09-02 prod bug (found verifying an unrelated
    WP-554/learning.cp_assessments gap): all seven tables in this loop
    (feed_weeks/marathon_content/answers/activity_log/assessments/
    training_progress/training_attempt) physically live in the PUBLIC schema
    of the learning-pool database, not under a "learning" schema -- confirmed
    live via to_regclass() against the real production database for every one
    of the seven tables (plus feed_sessions, which was already correct).
    The old 'learning.' prefix made every DELETE in this loop raise
    UndefinedTableError on the very first iteration; the single try/except
    around the whole block turned that into a required-leg failure for
    essentially every real delete_all_user_data() call -- account deletion
    was silently broken for (as far as could be determined) every user who
    triggered it."""
    source = inspect.getsource(delete_all_user_data)
    assert "'learning.' + table" not in source, "old wrong-schema prefix must be gone"
    assert "_delete_from_sql('public.' + table, 'chat_id = $1')" in source


class _DeleteConn:
    """Success-path double for the complete multi-pool deletion traversal."""

    def __init__(
        self,
        execute_error_for: str | None = None,
        error: Exception | None = None,
        fetchval_result=0,
        fetchrow_result=None,
    ):
        self.execute_error_for = execute_error_for
        self.error = error
        self.fetchval_result = fetchval_result
        self.fetchrow_result = fetchrow_result
        self.fetchrow_calls = []

    def transaction(self):
        return _FakeTransaction()

    async def execute(self, sql, *args):
        if self.execute_error_for and self.execute_error_for in sql:
            raise self.error or RuntimeError("injected deletion failure")
        return "DELETE 0"

    async def fetchval(self, sql, *args):
        return self.fetchval_result

    async def fetchrow(self, sql, *args):
        self.fetchrow_calls.append((sql, args))
        return self.fetchrow_result


class _AcquireConn:
    def __init__(self, conn=None, error: Exception | None = None):
        self.conn = conn or _DeleteConn()
        self.error = error

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self.conn

    async def __aexit__(self, *exc_info):
        return False


class _DeletePool:
    def __init__(self, conn=None, acquire_error: Exception | None = None):
        self.conn = conn or _DeleteConn()
        self.acquire_error = acquire_error

    def acquire(self):
        return _AcquireConn(self.conn, self.acquire_error)


def _patch_deletion_pools(
    monkeypatch,
    *,
    community_pool=None,
    main_pool=None,
    persona_pool=None,
    privacy_pool=None,
    learning_pool=None,
    secrets_pool=None,
):
    """Route every pool used by delete_all_user_data() to deterministic doubles."""
    success_pool = _DeletePool()
    main_pool = main_pool or success_pool
    community_pool = community_pool or success_pool
    persona_pool = persona_pool or success_pool
    privacy_pool = privacy_pool or success_pool
    learning_pool = learning_pool or success_pool
    secrets_pool = secrets_pool or success_pool

    async def main_getter():
        return main_pool

    async def success_getter():
        return success_pool

    async def community_getter():
        return community_pool

    async def persona_getter():
        return persona_pool

    async def privacy_getter():
        return privacy_pool

    async def learning_getter():
        return learning_pool

    async def secrets_getter():
        return secrets_pool

    monkeypatch.setattr(profile_queries, "get_pool", main_getter)
    monkeypatch.setattr(profile_queries, "get_learning_pool", learning_getter)
    monkeypatch.setattr(profile_queries, "get_health_pool", success_getter)
    monkeypatch.setattr(profile_queries, "get_privacy_deletion_pool", privacy_getter)
    monkeypatch.setattr(db_connection, "get_secrets_pool", secrets_getter)

    for getter_name in (
        "get_subscription_pool",
        "get_indicators_pool",
        "get_rewards_pool",
        "get_publication_pool",
        "get_lead_pool",
        "get_reference_pool",
        "get_fsm_pool",
        "get_journal_pool",
    ):
        monkeypatch.setattr(db_connection, getter_name, success_getter)
    monkeypatch.setattr(db_connection, "get_community_pool", community_getter)
    monkeypatch.setattr(db_connection, "get_persona_pool", persona_getter)


def test_required_pool_failure_raises_with_partial_result(monkeypatch):
    """A failed required leg must never return the dict consumed by the success UI."""
    community_pool = _DeletePool(acquire_error=RuntimeError("community unavailable"))
    _patch_deletion_pools(monkeypatch, community_pool=community_pool)

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert error.value.failed_components == ("community.club_account",)
    assert "users" in error.value.partial_result
    assert "123456" not in str(error.value)


def test_persona_identity_lookup_failure_blocks_success(monkeypatch):
    """A missing account-id lookup makes account-keyed legs unverifiable."""
    persona_pool = _DeletePool(acquire_error=RuntimeError("persona unavailable"))
    _patch_deletion_pools(monkeypatch, persona_pool=persona_pool)

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert error.value.failed_components == ("persona.identity_lookup",)


def test_journal_erasure_uses_verified_account_and_narrow_pool(monkeypatch):
    """The bot passes only persona's verified account ID to the narrow role."""
    account_id = "00000000-0000-0000-0000-000000000001"
    persona_conn = _DeleteConn(fetchval_result=account_id)
    privacy_conn = _DeleteConn(
        fetchrow_result={
            "rows_unlinked": 2,
            "rows_payload_scrubbed": 3,
            "tombstone_external_id": "forget-test",
        }
    )
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        privacy_pool=_DeletePool(conn=privacy_conn),
    )

    result = asyncio.run(delete_all_user_data(123456))

    assert result["journal_domain_event"] == 5
    assert len(privacy_conn.fetchrow_calls) == 1
    sql, args = privacy_conn.fetchrow_calls[0]
    assert "domain_event_forget_account" in sql
    assert args == (account_id, "self_service_account_deletion")


def test_journal_erasure_permission_failure_blocks_success(monkeypatch):
    """Losing EXECUTE must not let the user receive a false completion."""
    persona_conn = _DeleteConn(
        fetchval_result="00000000-0000-0000-0000-000000000001"
    )
    privacy_pool = _DeletePool(
        acquire_error=asyncpg.exceptions.InsufficientPrivilegeError("permission denied")
    )
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        privacy_pool=privacy_pool,
    )

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert "journal.domain_event" in error.value.failed_components
    assert error.value.partial_result["journal_domain_event"] == 0


def test_privacy_pool_has_no_broad_database_fallback():
    """A missing narrow credential must fail closed instead of using learning access."""
    source = inspect.getsource(db_connection.get_privacy_deletion_pool)

    assert "PRIVACY_DELETION_URL" in source
    assert "LEARNING_URL" not in source


def test_missing_classified_optional_table_does_not_fail_deletion(monkeypatch):
    """Only an explicitly optional table's UndefinedTableError is a safe skip."""
    main_conn = _DeleteConn(
        execute_error_for="public.assessments",
        error=asyncpg.exceptions.UndefinedTableError("relation does not exist"),
    )
    _patch_deletion_pools(monkeypatch, main_pool=_DeletePool(conn=main_conn))

    result = asyncio.run(delete_all_user_data(123456))

    assert result["assessments"] == 0


def test_optional_table_permission_error_blocks_success(monkeypatch):
    """Optional means schema-optional, not permission/error-optional."""
    main_conn = _DeleteConn(
        execute_error_for="public.assessments",
        error=asyncpg.exceptions.InsufficientPrivilegeError("permission denied"),
    )
    _patch_deletion_pools(monkeypatch, main_pool=_DeletePool(conn=main_conn))

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert "main.assessments" in error.value.failed_components


# WP-554 Ф11 (пир-сессия с Codex, 09.09): persona-финализатор — bot_profile/
# consent_grants/ory_identity, гейт `not failures`, счётчики публикуются только
# после commit.


def test_identity_finalizer_runs_after_all_other_legs():
    """Gate must sit after every other required leg, not interleaved — a leg
    added later in the function must still be able to block the finalizer."""
    source = inspect.getsource(delete_all_user_data)
    finalizer_idx = source.index("persona.identity_finalizer")
    total_idx = source.index("total = sum(result.values())")
    assert finalizer_idx < total_idx


def test_identity_finalizer_consent_and_ory_identity_gated_by_account_id():
    """bot_profile is deleted unconditionally (nullable account_id case);
    consent_grants/ory_identity only when account_id is known — same failure
    shape as every other account-id-keyed leg in this file."""
    source = inspect.getsource(delete_all_user_data)
    finalizer_idx = source.index("persona.identity_finalizer")
    block_start = source.rindex("if not failures:", 0, finalizer_idx)
    block = source[block_start:finalizer_idx]
    bot_profile_idx = block.index("DELETE FROM public.bot_profile")
    guard_idx = block.rindex("if account_id:", 0, block.index("DELETE FROM public.consent_grants"))
    assert guard_idx > bot_profile_idx, "bot_profile delete must not sit inside the account_id guard"
    assert "DELETE FROM public.ory_identity WHERE account_id = $1" in block[guard_idx:]


def test_identity_finalizer_deletes_bot_profile_without_account_id(monkeypatch):
    """No ory_identity row (account_id falsy) must still clean up a
    bot_profile row matched by chat_id — the nullable-FK case Codex found."""
    persona_conn = _DeleteConn(fetchval_result=0)
    _patch_deletion_pools(monkeypatch, persona_pool=_DeletePool(conn=persona_conn))

    result = asyncio.run(delete_all_user_data(123456))

    assert "persona_bot_profile" in result
    assert "persona_consent_grants" not in result
    assert "persona_ory_identity" not in result


def _privacy_pool_with_valid_erasure():
    """account_id-gated legs (journal.domain_event included) require a
    non-None fetchrow result from the privacy pool — same fixture shape as
    test_journal_erasure_uses_verified_account_and_narrow_pool above."""
    return _DeletePool(conn=_DeleteConn(fetchrow_result={
        "rows_unlinked": 0,
        "rows_payload_scrubbed": 0,
        "tombstone_external_id": "forget-test",
    }))


def test_identity_finalizer_deletes_all_three_with_known_account_id(monkeypatch):
    account_id = "00000000-0000-0000-0000-000000000002"
    persona_conn = _DeleteConn(fetchval_result=account_id)
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        privacy_pool=_privacy_pool_with_valid_erasure(),
    )

    result = asyncio.run(delete_all_user_data(123456))

    assert "persona_bot_profile" in result
    assert "persona_consent_grants" in result
    assert "persona_ory_identity" in result


def test_identity_finalizer_skipped_when_earlier_leg_failed(monkeypatch):
    """A failure anywhere earlier must leave ory_identity resolvable for the
    next retry attempt — the finalizer must not even try."""
    account_id = "00000000-0000-0000-0000-000000000003"
    persona_conn = _DeleteConn(fetchval_result=account_id)
    community_pool = _DeletePool(acquire_error=RuntimeError("community unavailable"))
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        community_pool=community_pool,
    )

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert "persona.identity_finalizer" not in error.value.failed_components
    assert "persona_bot_profile" not in error.value.partial_result
    assert "persona_ory_identity" not in error.value.partial_result


def test_identity_finalizer_rollback_does_not_leak_partial_counts(monkeypatch):
    """A failure on the second DELETE (consent_grants) must not leave the
    first DELETE's (bot_profile) count in the reported result — the whole
    persona transaction rolled back, so ory_identity is still there too."""
    account_id = "00000000-0000-0000-0000-000000000004"
    persona_conn = _DeleteConn(
        fetchval_result=account_id,
        execute_error_for="public.consent_grants",
        error=RuntimeError("injected consent_grants failure"),
    )
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        privacy_pool=_privacy_pool_with_valid_erasure(),
    )

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert "persona.identity_finalizer" in error.value.failed_components
    assert "persona_bot_profile" not in error.value.partial_result
    assert "persona_consent_grants" not in error.value.partial_result
    assert "persona_ory_identity" not in error.value.partial_result


def test_identity_finalizer_third_delete_failure_does_not_leak_earlier_counts(monkeypatch):
    """Same rollback guarantee, symmetric case: failure on the THIRD DELETE
    (ory_identity) must not leak the first two (bot_profile, consent_grants),
    which by themselves executed without error inside the same transaction."""
    account_id = "00000000-0000-0000-0000-000000000005"
    persona_conn = _DeleteConn(
        fetchval_result=account_id,
        execute_error_for="public.ory_identity",
        error=RuntimeError("injected ory_identity failure"),
    )
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=persona_conn),
        privacy_pool=_privacy_pool_with_valid_erasure(),
    )

    with pytest.raises(IncompleteUserDataDeletion) as error:
        asyncio.run(delete_all_user_data(123456))

    assert "persona.identity_finalizer" in error.value.failed_components
    assert "persona_bot_profile" not in error.value.partial_result
    assert "persona_consent_grants" not in error.value.partial_result
    assert "persona_ory_identity" not in error.value.partial_result


def test_identity_finalizer_deletes_consent_grants_before_ory_identity():
    """consent_grants.account_id has no ON DELETE CASCADE from ory_identity
    (mvp/006-persona-schema.sql) — deleting ory_identity first would raise a
    live FK violation. Position check, not just "both under the same guard"."""
    source = inspect.getsource(delete_all_user_data)
    finalizer_idx = source.index("persona.identity_finalizer")
    block = source[source.rindex("if not failures:", 0, finalizer_idx):finalizer_idx]
    assert block.index("DELETE FROM public.consent_grants") < block.index(
        "DELETE FROM public.ory_identity"
    )


# WP-554 Ф12: eleven bot-written tables the account deletion used to skip
# (found in the 29.09 actualisation, static scan of origin/new-architecture).

_F12_CHAT_ID = 123456
_F12_ACCOUNT_ID = "00000000-0000-0000-0000-0000000000f1"

# (pool, unique SQL fragment, required-leg component, result key)
_F12_LEGS = [
    ("main", "DELETE FROM public.helpdesk_tickets", "main.helpdesk_tickets", "helpdesk_tickets"),
    ("main", "DELETE FROM development.learning_history", "main.learning_history", "learning_history"),
    ("main", "DELETE FROM development.notification_queue", "main.notification_queue", "notification_queue"),
    ("main", "DELETE FROM development.nudge_receipt", "main.nudge_receipt", "nudge_receipt"),
    ("learning", "DELETE FROM public.reminder WHERE", "learning.reminder", "learning_reminder"),
    ("learning", "DELETE FROM learning.marathon_activity", "learning.marathon_activity", "learning_marathon_activity"),
    ("learning", "DELETE FROM learning.marathon_progress", "learning.marathon_progress", "learning_marathon_progress"),
    ("learning", "DELETE FROM learning.marathon_queue", "learning.marathon_queue", "learning_marathon_queue"),
    ("learning", "DELETE FROM learning.marathon_state", "learning.marathon_state", "learning_marathon_state"),
    ("learning", "DELETE FROM learning.onboarding_state", "learning.onboarding_state", "learning_onboarding_state"),
    ("secrets", "DELETE FROM public.ory_client_tokens", "secrets.ory_client_tokens", "secrets_ory_client_tokens"),
    # added after the cold review: tables that block or resurrect the deletion
    ("main", "DELETE FROM public.user_milestone_offers", "main.user_milestone_offers", "user_milestone_offers"),
    ("main", "DELETE FROM public.user_milestones", "main.user_milestones", "user_milestones"),
    ("secrets", "DELETE FROM public.external_auth_codes", "secrets.external_auth_codes", "secrets_external_auth_codes"),
]
_F12_MAIN_LEGS = [leg for leg in _F12_LEGS if leg[0] == "main"]
_F12_STRICT_LEGS = [leg for leg in _F12_LEGS if leg[0] != "main"]
_F12_IDS = [leg[3] for leg in _F12_LEGS]


class _RecordingConn(_DeleteConn):
    """_DeleteConn that keeps every executed (sql, args) and reports a fixed row count."""

    def __init__(self, delete_count: int = 0, **kwargs):
        super().__init__(**kwargs)
        self.delete_count = delete_count
        self.executed: list[tuple[str, tuple]] = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        await super().execute(sql, *args)  # raises the injected error, if it matches
        return f"DELETE {self.delete_count}"


def _f12_setup(monkeypatch, injected=None, delete_count=0, account_id=_F12_ACCOUNT_ID):
    """Recording doubles for the main, learning and secrets pools; persona knows account_id.

    injected = (pool, sql fragment, error): the statement containing the fragment raises.
    """
    conns = {kind: _RecordingConn(delete_count=delete_count) for kind in ("main", "learning", "secrets")}
    if injected:
        kind, fragment, error = injected
        conns[kind].execute_error_for = fragment
        conns[kind].error = error
    _patch_deletion_pools(
        monkeypatch,
        main_pool=_DeletePool(conn=conns["main"]),
        learning_pool=_DeletePool(conn=conns["learning"]),
        secrets_pool=_DeletePool(conn=conns["secrets"]),
        persona_pool=_DeletePool(conn=_DeleteConn(fetchval_result=account_id)),
        privacy_pool=_privacy_pool_with_valid_erasure(),
    )
    return conns


def test_main_pool_optional_tables_have_unique_result_keys():
    """result[table] is keyed by the bare table name for both main-pool lists."""
    tables = [table for _schema, table, _column in profile_queries._main_optional_tables()]
    assert len(tables) == len(set(tables))


def test_f12_each_bot_table_is_deleted_by_its_own_subject_key(monkeypatch):
    """Key semantics per table, taken from the DDL and the writers: BIGINT Telegram id
    everywhere except onboarding_state (account_id) and ory_client_tokens (account_id,
    plus the chat_id column that migration 030 added)."""
    conns = _f12_setup(monkeypatch, delete_count=2)

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    chat = (_F12_CHAT_ID,)
    expected = {
        "main": [
            ("DELETE FROM public.helpdesk_tickets WHERE chat_id = $1", chat),
            ("DELETE FROM development.learning_history WHERE user_id = $1", chat),
            ("DELETE FROM development.notification_queue WHERE chat_id = $1", chat),
            ("DELETE FROM development.nudge_receipt WHERE recipient_chat_id = $1", chat),
            ("DELETE FROM public.user_milestone_offers WHERE user_id = $1", chat),
            ("DELETE FROM public.user_milestones WHERE user_id = $1", chat),
        ],
        "learning": [
            ("DELETE FROM public.reminder WHERE chat_id = $1", chat),
            ("DELETE FROM learning.marathon_activity WHERE user_id = $1", chat),
            ("DELETE FROM learning.marathon_progress WHERE user_id = $1", chat),
            ("DELETE FROM learning.marathon_queue WHERE user_id = $1", chat),
            ("DELETE FROM learning.marathon_state WHERE user_id = $1", chat),
            ("DELETE FROM learning.onboarding_state WHERE account_id = $1::uuid", (_F12_ACCOUNT_ID,)),
        ],
        "secrets": [
            (
                "DELETE FROM public.ory_client_tokens WHERE chat_id = $1 OR account_id = $2::uuid",
                (_F12_CHAT_ID, _F12_ACCOUNT_ID),
            ),
            (
                "DELETE FROM public.external_auth_codes WHERE chat_id = $1 OR account_id = $2::uuid",
                (_F12_CHAT_ID, _F12_ACCOUNT_ID),
            ),
        ],
    }
    for kind, statements in expected.items():
        for statement in statements:
            assert conns[kind].executed.count(statement) == 1, statement
    for _kind, _fragment, _component, key in _F12_LEGS:
        assert result[key] == 2, key


def test_f12_without_account_id_tokens_still_go_by_chat_id_and_onboarding_is_skipped(monkeypatch):
    """No ory_identity row: the account-keyed onboarding row cannot be addressed, but the
    token pairs must still be found through the chat_id column."""
    conns = _f12_setup(monkeypatch, account_id=None)

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    token_delete = (
        "DELETE FROM public.ory_client_tokens WHERE chat_id = $1 OR account_id = $2::uuid",
        (_F12_CHAT_ID, None),
    )
    assert token_delete in conns["secrets"].executed
    assert not any("onboarding_state" in sql for sql, _args in conns["learning"].executed)
    assert result["learning_onboarding_state"] == 0


def _f12_failures():
    """Two error classes: a database refusal and a timeout that is not a PostgresError."""
    leaked = f"key ({_F12_CHAT_ID}) {_F12_ACCOUNT_ID}"
    return [
        pytest.param(lambda: asyncpg.exceptions.InsufficientPrivilegeError(f"permission denied for {leaked}"), id="privilege"),
        pytest.param(lambda: TimeoutError(f"timed out for {leaked}"), id="timeout"),
    ]


@pytest.mark.parametrize("make_error", _f12_failures())
@pytest.mark.parametrize("pool, fragment, component, key", _F12_LEGS, ids=_F12_IDS)
def test_f12_failing_leg_is_named_and_blocks_the_identity_finalizer(
    monkeypatch, pool, fragment, component, key, make_error
):
    """A real failure (not an absent table) must not read as success, must name exactly its
    own leg, must not stop the other legs, and must leave ory_identity in place so the
    retry can resolve the account."""
    conns = _f12_setup(monkeypatch, injected=(pool, fragment, make_error()))

    with pytest.raises(IncompleteUserDataDeletion) as raised:
        asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    failure = raised.value
    assert failure.failed_components == (component,)
    assert failure.partial_result[key] == 0
    assert "persona_ory_identity" not in failure.partial_result
    assert str(_F12_CHAT_ID) not in str(failure)
    assert _F12_ACCOUNT_ID not in str(failure)
    for _pool, other_fragment, other_component, _key in _F12_LEGS:
        attempted = [sql for sql, _args in conns[_pool].executed]
        assert any(other_fragment in sql for sql in attempted), f"{other_component} was never attempted"


@pytest.mark.parametrize("pool, fragment, component, key", _F12_MAIN_LEGS, ids=[leg[3] for leg in _F12_MAIN_LEGS])
def test_f12_main_pool_table_that_does_not_exist_is_skipped(monkeypatch, pool, fragment, component, key):
    """The main database has no live catalogue check: an absent table holds no data."""
    error = asyncpg.exceptions.UndefinedTableError("relation does not exist")
    _f12_setup(monkeypatch, injected=(pool, fragment, error))

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert result[key] == 0


@pytest.mark.parametrize("pool, fragment, component, key", _F12_STRICT_LEGS, ids=[leg[3] for leg in _F12_STRICT_LEGS])
def test_f12_learning_and_secrets_tables_must_exist(monkeypatch, pool, fragment, component, key):
    """These tables are created by migrations 025/029 and exist in the live catalogue, so a
    missing one means the deletion is looking in the wrong place: fail, do not skip."""
    error = asyncpg.exceptions.UndefinedTableError("relation does not exist")
    _f12_setup(monkeypatch, injected=(pool, fragment, error))

    with pytest.raises(IncompleteUserDataDeletion) as raised:
        asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert raised.value.failed_components == (component,)


_STAGE_CHECK_DELETE = "DELETE FROM learning.stage_requirement_check WHERE account_id = $1::uuid"


def test_stage_checks_deleted(monkeypatch):
    conns = _f12_setup(monkeypatch, delete_count=2)

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert conns["learning"].executed.count((_STAGE_CHECK_DELETE, (_F12_ACCOUNT_ID,))) == 1
    assert result["learning_stage_requirement_check"] == 2


def test_stage_checks_no_account(monkeypatch):
    conns = _f12_setup(monkeypatch, account_id=None)

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert not any("stage_requirement_check" in sql for sql, _args in conns["learning"].executed)
    assert result["learning_stage_requirement_check"] == 0


def test_stage_checks_refusal(monkeypatch):
    error = asyncpg.exceptions.InsufficientPrivilegeError("permission denied")
    _f12_setup(monkeypatch, injected=("learning", _STAGE_CHECK_DELETE, error))

    with pytest.raises(IncompleteUserDataDeletion) as raised:
        asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert raised.value.failed_components == ("learning.stage_requirement_check",)
    assert "persona_ory_identity" not in raised.value.partial_result


def test_stage_checks_no_table(monkeypatch):
    error = asyncpg.exceptions.UndefinedTableError("relation does not exist")
    _f12_setup(monkeypatch, injected=("learning", _STAGE_CHECK_DELETE, error))

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert result["learning_stage_requirement_check"] == 0


def _rendered_log(caplog) -> str:
    """Every record as the formatter prints it, traceback included (exc_info is rendered)."""
    formatter = logging.Formatter("%(message)s")
    return "\n".join(formatter.format(record) for record in caplog.records)


def test_f12_failure_logs_carry_no_subject_identifiers(monkeypatch, caplog):
    """The database error text carries the key value (asyncpg DETAIL); the leg log must
    name the component and the exception class only, with no traceback attached."""
    error = asyncpg.exceptions.InsufficientPrivilegeError(
        f"permission denied for key ({_F12_CHAT_ID}) {_F12_ACCOUNT_ID}"
    )
    _f12_setup(monkeypatch, injected=("learning", "DELETE FROM learning.marathon_state", error))

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(IncompleteUserDataDeletion):
            asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    logged = _rendered_log(caplog)
    assert "learning.marathon_state (InsufficientPrivilegeError)" in logged
    assert str(_F12_CHAT_ID) not in logged
    assert _F12_ACCOUNT_ID not in logged


def test_f12_skip_log_names_the_table_but_not_the_subject(monkeypatch, caplog):
    error = asyncpg.exceptions.UndefinedTableError("relation does not exist")
    _f12_setup(monkeypatch, injected=("main", "DELETE FROM development.nudge_receipt", error))

    with caplog.at_level(logging.DEBUG):
        asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    logged = _rendered_log(caplog)
    assert "development.nudge_receipt" in logged
    assert str(_F12_CHAT_ID) not in logged


@pytest.mark.parametrize("pool, fragment, component, key", _F12_MAIN_LEGS, ids=[leg[3] for leg in _F12_MAIN_LEGS])
def test_f12_undefined_column_in_a_main_leg_is_a_failure_not_a_skip(monkeypatch, pool, fragment, component, key):
    """Only a missing table is skippable; a wrong column name means the key is wrong."""
    error = asyncpg.exceptions.UndefinedColumnError('column "x" does not exist')
    _f12_setup(monkeypatch, injected=(pool, fragment, error))

    with pytest.raises(IncompleteUserDataDeletion) as raised:
        asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert raised.value.failed_components == (component,)


def test_f12_onboarding_is_keyed_by_the_persona_account_not_by_the_dt_token_id(monkeypatch):
    """The Digital Twin id from secrets.dt_tokens is a different identifier."""
    conns = _f12_setup(monkeypatch)
    conns["secrets"].fetchrow_result = {"dt_user_id": "00000000-0000-0000-0000-00000000dead"}

    asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    onboarding = [args for sql, args in conns["learning"].executed if "learning.onboarding_state" in sql]
    assert onboarding == [(_F12_ACCOUNT_ID,)]


class _AbortAwareConn:
    """PostgreSQL-like double: an error inside a plain transaction aborts it until it ends."""

    def __init__(self, inner, error_fragment, error):
        self.inner = inner
        self.error_fragment = error_fragment
        self.error = error
        self.depth = 0
        self.aborted = False

    def transaction(self):
        conn = self

        class _Transaction:
            async def __aenter__(self):
                conn.depth += 1
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                conn.depth -= 1
                if exc_type is not None or conn.depth == 0:
                    conn.aborted = False
                return False

        return _Transaction()

    async def execute(self, sql, *args):
        if self.aborted:
            raise asyncpg.exceptions.InFailedSQLTransactionError("current transaction is aborted")
        if self.error_fragment in sql:
            if self.depth == 1:
                self.aborted = True
            raise self.error
        return await self.inner.execute(sql, *args)

    async def fetchval(self, sql, *args):
        return await self.inner.fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        return await self.inner.fetchrow(sql, *args)


def test_f12_skipped_missing_table_does_not_poison_the_later_main_legs(monkeypatch):
    """The 2026-08-07 incident class: one absent table inside a shared transaction aborts
    every statement after it. The optional legs must stay outside any transaction."""
    conns = _f12_setup(monkeypatch)
    conn = _AbortAwareConn(
        conns["main"],
        "DELETE FROM development.notification_queue",
        asyncpg.exceptions.UndefinedTableError("relation does not exist"),
    )
    monkeypatch.setattr(profile_queries, "get_pool", _async_value(_DeletePool(conn=conn)))

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert result["notification_queue"] == 0
    assert result["nudge_receipt"] == 0
    assert result["user_milestones"] == 0


def _async_value(value):
    async def getter():
        return value

    return getter


def _executed_order(conns, pool):
    return [sql for sql, _args in conns[pool].executed]


def test_f12_source_tables_are_deleted_before_their_derived_tables(monkeypatch):
    """marathon_activity is upserted nightly from marathon_state; auth codes must go before
    the token pairs an exchange would create from them."""
    conns = _f12_setup(monkeypatch)

    asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    learning = _executed_order(conns, "learning")
    state_at = next(i for i, sql in enumerate(learning) if "learning.marathon_state" in sql)
    activity_at = next(i for i, sql in enumerate(learning) if "learning.marathon_activity" in sql)
    assert state_at < activity_at
    secrets = _executed_order(conns, "secrets")
    codes_at = next(i for i, sql in enumerate(secrets) if "public.external_auth_codes" in sql)
    tokens_at = next(i for i, sql in enumerate(secrets) if "public.ory_client_tokens" in sql)
    assert codes_at < tokens_at


def test_f12_tables_with_a_foreign_key_to_users_are_deleted_before_the_users_row(monkeypatch):
    """user_milestones and user_milestone_offers reference users(telegram_id) without a
    cascade (migrations 027, 028): the users delete fails while one of their rows exists."""
    conns = _f12_setup(monkeypatch)

    asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    main = _executed_order(conns, "main")
    users_at = next(i for i, sql in enumerate(main) if sql.startswith("DELETE FROM public.users "))
    for table in ("user_milestone_offers", "user_milestones"):
        table_at = next(i for i, sql in enumerate(main) if f"DELETE FROM public.{table} " in sql)
        assert table_at < users_at, table


class _RlsRecordingConn(_DeleteConn):
    """Indicators double that records statements with the open transaction."""

    def __init__(self):
        super().__init__()
        self.statements = []
        self.transactions = 0

    def transaction(self):
        self.transactions += 1
        return super().transaction()

    async def execute(self, sql, *args):
        self.statements.append((self.transactions, sql, args))
        return "DELETE 1"


def test_indicators_deletes_set_their_own_rls_context(monkeypatch):
    """WP-544 F16: without the owner role RLS applies. calculated_profile is keyed
    by the Ory account id, digital_twins by dt_user_id; each DELETE must run in its
    own transaction after setting app.account_id to the key of that table."""
    account_id = "00000000-0000-0000-0000-00000000000a"
    dt_user_id = "00000000-0000-0000-0000-00000000000b"
    _patch_deletion_pools(
        monkeypatch,
        persona_pool=_DeletePool(conn=_DeleteConn(fetchval_result=account_id)),
        privacy_pool=_privacy_pool_with_valid_erasure(),
        secrets_pool=_DeletePool(conn=_DeleteConn(fetchrow_result={"dt_user_id": dt_user_id})),
    )
    indicators_conn = _RlsRecordingConn()
    indicators_pool = _DeletePool(conn=indicators_conn)

    async def indicators_getter():
        return indicators_pool

    monkeypatch.setattr(db_connection, "get_indicators_pool", indicators_getter)

    result = asyncio.run(delete_all_user_data(123456))

    set_config = "SELECT set_config('app.account_id', $1, true)"
    assert indicators_conn.statements == [
        (1, set_config, (account_id,)),
        (1, "DELETE FROM public.calculated_profile WHERE account_id = $1::uuid", (account_id,)),
        (2, set_config, (dt_user_id,)),
        (2, "DELETE FROM public.digital_twins WHERE user_id = $1", (dt_user_id,)),
    ]
    assert result["indicators_calculated_profile"] == 1
    assert result["indicators_digital_twins"] == 1


def test_wp578_dropped_ory_login_table_is_not_touched(monkeypatch):
    """WP-578 F29: migration 057 drops ory_login_links, so erasure no longer queries it."""
    conns = _f12_setup(monkeypatch, delete_count=1)

    result = asyncio.run(delete_all_user_data(_F12_CHAT_ID))

    assert not [sql for sql, _ in conns["secrets"].executed if "ory_login_links" in sql]
    assert "secrets_ory_login_links" not in result
