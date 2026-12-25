from __future__ import annotations

"""
Агрегированный профиль знаний пользователя.

Собственный JOIN (не через VIEW user_knowledge_profile — та не используется
ни одним потребителем, см. db/models.py).
"""

from typing import Optional

import asyncpg

from db.connection import (
    get_health_pool,
    get_persona_pool,
    get_journal_pool,
    get_learning_pool,
    get_pool,
    get_privacy_deletion_pool,
)
from config import PROTECTED_ACCOUNT_EMAILS, get_logger
from db.sql_helpers import delete_from as _delete_from_sql
from db.queries.erasure import ErasureMarkUnavailable, record_erasure

logger = get_logger(__name__)

# Optional user-data tables in the main pool, deleted by delete_all_user_data()
# outside the core transaction so a missing/optional table cannot abort the
# identity deletion. column = the identifier that stores THIS user's own id
# (verified against db/models.py) — not a group/channel id some tables also
# happen to name chat_id (e.g. community_members, see WP query in db/queries/workshop.py).
OPTIONAL_CHAT_TABLES = [
    ('assessments', 'chat_id'),
    ('channel_mentions_log', 'mentioned_chat_id'),
    # legacy-имя (мн. число); переехала в channel_monitor, publication пул,
    # WP-253 — здесь физически не существует. См. test_channel_monitors_*
    # в tests/test_delete_all_user_data_tables.py.
    ('channel_monitors', 'chat_id'),
    ('community_members', 'telegram_id'),
    ('conversion_events', 'chat_id'),
    ('discourse_accounts', 'chat_id'),
    ('dt_tokens', 'chat_id'),
    ('github_connections', 'chat_id'),
    ('google_calendar_connections', 'chat_id'),
    # WP-554 Ф12: chat_id BIGINT, topic + Chatwoot ids (migration 015, db/queries/helpdesk.py)
    ('helpdesk_tickets', 'chat_id'),
    ('internship_payment_checks', 'telegram_id'),
    ('oauth_pending_states', 'telegram_user_id'),
    ('ory_tokens', 'chat_id'),
    ('published_posts', 'chat_id'),
    ('scheduled_publications', 'chat_id'),
    ('tier_events', 'chat_id'),
    ('training_attempts', 'chat_id'),
    ('training_children', 'chat_id'),
    ('training_progress', 'chat_id'),
    ('training_settings', 'chat_id'),
    # WP-554 Ф12 (review): foreign key to users(telegram_id) without ON DELETE CASCADE
    # (migrations 027, 028): a leftover row would make the users delete below fail.
    ('user_milestone_offers', 'user_id'),
    ('user_milestones', 'user_id'),
    ('workshop_payments', 'telegram_id'),
]

# WP-554 Ф12: same contract as OPTIONAL_CHAT_TABLES for bot-owned tables of the
# `development` schema (none has a foreign key to public.users, so they stay outside
# the core transaction). learning_history has no writer in the bot: the migration-007
# trigger materialises it from development.user_events, hence the same user_id key.
OPTIONAL_DEVELOPMENT_TABLES = [
    ('learning_history', 'user_id'),
    ('notification_queue', 'chat_id'),
    ('nudge_receipt', 'recipient_chat_id'),
    ('voice_operation', 'chat_id'),
]

# WP-554 Ф12: (schema, table, column) of bot-written learning-pool tables keyed by the
# Telegram id (the marathon tables call it user_id). Unlike the main-pool lists a
# missing table here is a failed required leg: migration 025 creates all five.
# marathon_state goes before marathon_activity: the nightly batch derives the latter from it.
LEARNING_CHAT_TABLES = [
    ('public', 'reminder', 'chat_id'),
    ('learning', 'marathon_state', 'user_id'),
    ('learning', 'marathon_activity', 'user_id'),
    ('learning', 'marathon_queue', 'user_id'),
    ('learning', 'marathon_progress', 'user_id'),
]

# WP-554 Ф12 (review): auth codes go before token pairs, so an exchange in flight cannot
# re-create the pair after its rows are gone. Both tables have chat_id and account_id.
SECRETS_CLIENT_TABLES = ['external_auth_codes', 'ory_client_tokens']


def _main_optional_tables():
    """(schema, table, column) for every schema-optional table of the main pool."""
    for table, column in OPTIONAL_CHAT_TABLES:
        yield 'public', table, column
    for table, column in OPTIONAL_DEVELOPMENT_TABLES:
        yield 'development', table, column


class ProtectedAccountDeletion(RuntimeError):
    """The chat is linked to an account listed in PROTECTED_ACCOUNT_EMAILS; nothing was deleted."""


async def _refuse_protected_account(chat_id: int) -> None:
    """Stop before any deletion when the linked platform account is protected (WP-554 F17).

    A failed lookup also stops the deletion while a list is set: an unknown account cannot be shown
    to be unprotected.
    """
    if not PROTECTED_ACCOUNT_EMAILS:
        return
    try:
        pool = await get_persona_pool()
        async with pool.acquire() as conn:
            email = await conn.fetchval(
                "SELECT email FROM public.ory_identity WHERE telegram_id = $1", chat_id
            )
    except Exception as e:
        raise IncompleteUserDataDeletion(["account.protection_check"], {}) from e
    if email and email.strip().lower() in PROTECTED_ACCOUNT_EMAILS:
        logger.warning("[DELETE] refused: the linked account is protected from deletion")
        raise ProtectedAccountDeletion("linked account is protected from deletion")


class IncompleteUserDataDeletion(RuntimeError):
    """One or more required storage legs could not be verified as deleted.

    ``partial_result`` is deliberately retained for retry/audit code, while the
    exception prevents callers from presenting a partial cleanup as success.
    Neither the message nor the component names contain a subject identifier.
    """

    def __init__(self, failed_components: list[str], partial_result: dict[str, int]):
        self.failed_components = tuple(dict.fromkeys(failed_components))
        self.partial_result = dict(partial_result)
        components = ", ".join(self.failed_components)
        super().__init__(f"Required deletion legs failed: {components}")


def _record_required_cleanup_failure(
    failures: list[str],
    component: str,
    error: Exception,
) -> None:
    """Record a required-leg failure without logging subject data or SQL args."""
    failures.append(component)
    logger.warning(
        "[DELETE] required cleanup failed for %s (%s)",
        component,
        type(error).__name__,
    )


async def get_knowledge_profile(chat_id: int) -> Optional[dict]:
    """Агрегированный профиль знаний пользователя (мультипул после WP-268 Phase 5 G5).

    - Профиль + состояние + feed stats: bot_data
    - Ответы (theory/wp counts): learning BD
    - QA count: journal BD
    """
    # 1. Base profile from main pool (users + user_state)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow('''
            SELECT
                s.chat_id,
                u.name, u.occupation, u.role, u.domain,
                u.interests, u.goals, u.motivation,
                u.language, u.experience_level,
                s.mode, s.marathon_status, s.feed_status,
                s.current_topic_index, s.complexity_level,
                s.assessment_state, s.assessment_date,
                s.active_days_total, s.active_days_streak, s.longest_streak,
                s.last_active_date,
                u.created_at, u.updated_at, u.dt_connected_at, u.ory_id::text AS dt_user_id
            FROM development.user_state s
            JOIN public.users u ON u.id = s.user_id
            WHERE s.chat_id = $1
        ''', chat_id)
    if not row:
        return None
    result = dict(row)

    # 1b. Feed stats from learning pool (feed_weeks/feed_sessions → WP-253)
    try:
        lpool = await get_learning_pool()
        async with lpool.acquire() as lc:
            result['total_digests'] = await lc.fetchval(
                '''SELECT COUNT(*) FROM public.feed_sessions fs
                   JOIN public.feed_weeks fw ON fs.week_id = fw.id
                   WHERE fw.chat_id = $1''', chat_id) or 0
            result['total_fixations'] = await lc.fetchval(
                '''SELECT COUNT(*) FROM public.feed_sessions fs
                   JOIN public.feed_weeks fw ON fs.week_id = fw.id
                   WHERE fw.chat_id = $1 AND fs.status = 'completed' ''', chat_id) or 0
            result['current_feed_topics'] = await lc.fetchval(
                '''SELECT accepted_topics FROM public.feed_weeks
                   WHERE chat_id = $1 AND status = 'active'
                   ORDER BY created_at DESC LIMIT 1''', chat_id)
    except Exception as e:
        logger.warning(f"[Profile] learning pool feed stats failed: {e}")
        result['total_digests'] = 0
        result['total_fixations'] = 0
        result['current_feed_topics'] = None

    # 2. Answer counts from learning BD
    try:
        lp = await get_learning_pool()
        async with lp.acquire() as lc:
            theory = await lc.fetchval(
                "SELECT COUNT(*) FROM public.answers WHERE chat_id=$1 AND answer_type='theory_answer'", chat_id)
            wp = await lc.fetchval(
                "SELECT COUNT(*) FROM public.answers WHERE chat_id=$1 AND answer_type='work_product'", chat_id)
        result['theory_answers_count'] = theory or 0
        result['work_products_count'] = wp or 0
    except Exception as e:
        logger.warning(f"[Profile] learning pool answers failed: {e}")
        result['theory_answers_count'] = 0
        result['work_products_count'] = 0

    # 3. QA count from journal BD
    try:
        jp = await get_journal_pool()
        async with jp.acquire() as jc:
            qa_count = await jc.fetchval(
                "SELECT COUNT(*) FROM public.qa_history WHERE chat_id=$1", chat_id)
        result['qa_count'] = qa_count or 0
    except Exception as e:
        logger.warning(f"[Profile] journal pool qa failed: {e}")
        result['qa_count'] = 0

    return result


async def _delete_tolerant(conn, sql: str, chat_id: int, table_label: str) -> int:
    """DELETE в собственном SAVEPOINT (вложенная conn.transaction()); гасит
    только UndefinedTableError — WP-253/легаси-миграции оставляют часть таблиц
    физически отсутствующими в проде (SKIP_DB_MIGRATIONS=true, db/models.py не
    гарантия реальной схемы). Любая другая ошибка обязана уронить всю
    операцию — молчаливое "удалили" при реальном сбое хуже честного краха.
    Найдено и согласовано в пир-сессии с Codex 2026-08-07 (channel_monitors
    тем же классом бага уже роняла эту функцию утром).
    """
    try:
        async with conn.transaction():
            deleted = await conn.execute(sql, chat_id)
            return _parse_delete_count(deleted)
    except asyncpg.exceptions.UndefinedTableError:
        logger.warning(f"[DELETE] {table_label} does not exist, skipping")
        return 0


async def delete_all_user_data(chat_id: int) -> dict:
    """Каскадное удаление ВСЕХ данных пользователя из всех таблиц.

    Порядок: зависимые таблицы → user_state → users, затем вторичные БД
    (подписки, интеграции, награды, публикации, Digital Twin).
    Возвращает dict с количеством удалённых строк по таблицам.

    Raises:
        IncompleteUserDataDeletion: хотя бы одна обязательная нога не смогла
            подтвердить удаление. Исключение содержит частичный результат для
            будущего повтора, но не позволяет интерфейсу показать ложный успех.

    Ref: DP.D.028 (User Data Tiers — протокол удаления), WP-476 (ЦД в удалении).
    """
    await _refuse_protected_account(chat_id)

    # WP-554 F17: the erasure mark comes first and alone; without it the LMS loader would recreate the
    # person within a minute, so nothing is deleted when it cannot be written.
    try:
        await record_erasure(chat_id)
    except ErasureMarkUnavailable as e:
        failures: list[str] = []
        _record_required_cleanup_failure(failures, "erasure.mark", e)
        raise IncompleteUserDataDeletion(failures, {}) from e

    pool = await get_pool()
    result = {}
    failures = []

    async with pool.acquire() as conn:
        for schema, table, column in _main_optional_tables():
            try:
                deleted = await conn.execute(
                    _delete_from_sql(f'{schema}.{table}', f'{column} = $1'), chat_id
                )
                result[table] = _parse_delete_count(deleted)
            except asyncpg.exceptions.UndefinedTableError:
                logger.warning(
                    "[DELETE] optional table %s.%s does not exist, skipping", schema, table
                )
                result[table] = 0
            except Exception as e:
                _record_required_cleanup_failure(failures, f"main.{table}", e)
                result[table] = 0

    async with pool.acquire() as conn:
        async with conn.transaction():
            # WP-268 Phase 3 Block 2: qa_history вынесен в journal БД (см. ниже)
            # WP-268 Phase 5 G5: answers/activity_log/assessments вынесены в learning BD (см. ниже)
            # WP-253: feed_week/feed_session/marathon_content → learning pool (см. ниже)
            # Вспомогательные таблицы — через _delete_tolerant (см. её docstring).
            for table in ('reminders', 'feedback_reports', 'subscriptions'):
                result[table] = await _delete_tolerant(
                    conn, _delete_from_sql(f'public.{table}', 'chat_id = $1'), chat_id, table
                )

            # service_usage — таблица с user_id вместо chat_id.
            result['service_usage'] = await _delete_tolerant(
                conn, _delete_from_sql('public.service_usage', 'user_id = $1'), chat_id,
                'service_usage',
            )

            result['user_events'] = await _delete_tolerant(
                conn, 'DELETE FROM development.user_events WHERE user_id = $1', chat_id,
                'development.user_events',
            )

            # Bot state — обязательная, ошибку не глушим (в отличие от таблиц выше/ниже).
            deleted = await conn.execute(
                'DELETE FROM development.user_state WHERE chat_id = $1', chat_id
            )
            result['user_state'] = _parse_delete_count(deleted)

            # WP-7 Ф48: атомарный гейт счётчика активных дней. Порядок ПОСЛЕ
            # user_state — тот же, что record_active_day() (db/queries/activity.py)
            # и _reset_stats() (states/utilities/mydata.py) требуют во избежание
            # deadlock при конкурентном удалении аккаунта и записи активности для
            # одного chat_id (комментарий в обоих местах).
            result['daily_activity_marker'] = await _delete_tolerant(
                conn, 'DELETE FROM development.daily_activity_marker WHERE chat_id = $1',
                chat_id, 'development.daily_activity_marker',
            )

            # Identity — последняя (FK от user_state)
            deleted = await conn.execute(
                'DELETE FROM public.users WHERE telegram_id = $1', chat_id
            )
            result['users'] = _parse_delete_count(deleted)

    # Ory account UUID, резолвится один раз — subscription.contract, indicators,
    # rewards, persona и secrets ниже все ключуются по нему, не по chat_id
    # (core/access.py, core/tier_detector.py, db/queries/rewards.py). Neon не
    # поддерживает cross-DB JOIN, поэтому каждый пул ниже получает его отдельным
    # параметром. Нет записи в ory_identity → все account_id-блоки пишут result[x]=0.
    account_id = None
    try:
        from db.connection import get_persona_pool
        persona_pool = await get_persona_pool()
        async with persona_pool.acquire() as pconn:
            account_id = await pconn.fetchval(
                'SELECT account_id FROM public.ory_identity WHERE telegram_id = $1', chat_id
            )
    except Exception as e:
        _record_required_cleanup_failure(failures, "persona.identity_lookup", e)

    # WP-554 Ф7: account_id comes only from the verified persona mapping above,
    # never from a user-supplied command parameter. The dedicated role can invoke
    # this SECURITY DEFINER function but cannot read or change journal tables.
    if account_id:
        try:
            privacy_pool = await get_privacy_deletion_pool()
            async with privacy_pool.acquire() as privacy_conn:
                erased = await privacy_conn.fetchrow(
                    '''SELECT rows_unlinked, rows_payload_scrubbed, tombstone_external_id
                       FROM public.domain_event_forget_account($1::uuid, $2)''',
                    account_id,
                    "self_service_account_deletion",
                )
                if erased is None:
                    raise RuntimeError("domain-event erasure returned no result")
                result["journal_domain_event"] = (
                    int(erased["rows_unlinked"])
                    + int(erased["rows_payload_scrubbed"])
                )
        except Exception as e:
            _record_required_cleanup_failure(failures, "journal.domain_event", e)
            result["journal_domain_event"] = 0
    else:
        result["journal_domain_event"] = 0

    # WP-476: Digital Twin data lives in the indicators DB; the canonical user_id
    # in digital_twins is dt_user_id from secrets.dt_tokens, falling back to the
    # Ory account id. Resolve the id before deleting the token row, then remove both.
    dt_user_id = None
    try:
        from db.connection import get_secrets_pool
        secrets_pool = await get_secrets_pool()
        async with secrets_pool.acquire() as sconn:
            dt_row = await sconn.fetchrow(
                'SELECT dt_user_id FROM public.dt_tokens WHERE chat_id = $1', chat_id
            )
            if dt_row:
                dt_user_id = dt_row['dt_user_id']
            deleted = await sconn.execute(
                'DELETE FROM public.dt_tokens WHERE chat_id = $1', chat_id
            )
            result['secrets_dt_tokens'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "secrets.dt_tokens", e)
        result['secrets_dt_tokens'] = 0

    # persona.user_integrations (WakaTime, GitHub OAuth tokens — 12-BC архитектура)
    if account_id:
        try:
            persona_pool = await get_persona_pool()
            async with persona_pool.acquire() as pconn:
                deleted = await pconn.execute(
                    'DELETE FROM public.user_integrations WHERE account_id = $1', account_id
                )
                result['persona_user_integrations'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "persona.user_integrations", e)
            result['persona_user_integrations'] = 0
    else:
        result['persona_user_integrations'] = 0

    # WP-253 Gap C: github_connections живут в secrets Neon БД (после миграции от bot_data)
    if account_id:
        try:
            from db.connection import get_secrets_pool
            secrets_pool = await get_secrets_pool()
            async with secrets_pool.acquire() as sconn:
                deleted = await sconn.execute(
                    'DELETE FROM public.github_connections WHERE user_uuid = $1', account_id
                )
                result['secrets_github_connections'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "secrets.github_connections", e)
            result['secrets_github_connections'] = 0
    else:
        result['secrets_github_connections'] = 0

    # WP-554 Ф12: external-client (MCP) auth codes and token pairs. account_id is NOT NULL,
    # chat_id came to the token table later (migration 030) and is NULL on older rows, so
    # match on either.
    for table in SECRETS_CLIENT_TABLES:
        try:
            from db.connection import get_secrets_pool
            secrets_pool = await get_secrets_pool()
            async with secrets_pool.acquire() as sconn:
                deleted = await sconn.execute(
                    _delete_from_sql(f'public.{table}', 'chat_id = $1 OR account_id = $2::uuid'),
                    chat_id, account_id,
                )
            result[f'secrets_{table}'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, f"secrets.{table}", e)
            result[f'secrets_{table}'] = 0

    # WP-253 lift-and-shift: subscription.contract (core/access.py) — ключ account_id.
    if account_id:
        try:
            from db.connection import get_subscription_pool
            sub_pool = await get_subscription_pool()
            async with sub_pool.acquire() as subconn:
                deleted = await subconn.execute(
                    'DELETE FROM public.contract WHERE account_id = $1', account_id
                )
                result['subscription_contract'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "subscription.contract", e)
            result['subscription_contract'] = 0
    else:
        result['subscription_contract'] = 0

    # WP-476: remove Digital Twin data from indicators DB. The canonical key is
    # dt_user_id (from secrets.dt_tokens) when available, otherwise the Ory account id.
    twin_user_id = dt_user_id or account_id
    if twin_user_id:
        try:
            from db.connection import get_indicators_pool
            from db.rls import with_user_context
            ind_pool = await get_indicators_pool()
            # WP-544 F16: RLS compares each table's key with app.account_id, and
            # the two keys differ, so each DELETE runs in its own transaction
            # with its own context value.
            deleted = await with_user_context(
                ind_pool,
                str(account_id),
                lambda conn: conn.execute(
                    'DELETE FROM public.calculated_profile WHERE account_id = $1::uuid',
                    str(account_id),
                ),
            )
            result['indicators_calculated_profile'] = _parse_delete_count(deleted)
            deleted = await with_user_context(
                ind_pool,
                str(twin_user_id),
                lambda conn: conn.execute(
                    # digital_twins.user_id is text: comparing it with a uuid parameter
                    # raises "operator does not exist" and the delete never ran.
                    'DELETE FROM public.digital_twins WHERE user_id = $1',
                    str(twin_user_id),
                ),
            )
            result['indicators_digital_twins'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "indicators", e)
            result['indicators_calculated_profile'] = 0
            result['indicators_digital_twins'] = 0
    else:
        result['indicators_calculated_profile'] = 0
        result['indicators_digital_twins'] = 0

    # WP-253 Ф9.3 + WP-547 (migration 041): rewards.point_balances, ключ account_id.
    # Прямой DELETE запрещён ролью points_redeemer (protected burn-path cutover,
    # 2026-09-01) — удаление идёт только через SECURITY DEFINER erase_account_balance,
    # которая берёт тот же account advisory lock, что apply_confirmed_burn_v1.
    if account_id:
        try:
            from db.connection import get_rewards_pool
            rewards_pool = await get_rewards_pool()
            async with rewards_pool.acquire() as rewconn:
                deleted = await rewconn.fetchval(
                    'SELECT public.erase_account_balance($1::uuid)', account_id
                )
                result['rewards_point_balances'] = int(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "rewards.point_balances", e)
            result['rewards_point_balances'] = 0
    else:
        result['rewards_point_balances'] = 0

    # WP-554 (найдено 2026-09-02, WP-417 Ф-cutover-scope): learning.cp_assessments
    # (ступень развития/cp-профиль, db/queries/cp_assessment.py) ключуется account_id,
    # тот же learning-пул, что и chat_id-цикл ниже — отдельный блок, не строка того
    # цикла, потому что ключ другой.
    if account_id:
        try:
            learning_account_pool = await get_learning_pool()
            async with learning_account_pool.acquire() as lacconn:
                deleted = await lacconn.execute(
                    'DELETE FROM learning.cp_assessments WHERE account_id = $1::uuid',
                    account_id
                )
                result['learning_cp_assessments'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "learning.cp_assessments", e)
            result['learning_cp_assessments'] = 0
    else:
        result['learning_cp_assessments'] = 0

    # WP-554 Ф12: learning.onboarding_state (referral source, upgrade markers) —
    # account_id key and gate like cp_assessments above, own required-leg component.
    if account_id:
        try:
            learning_onboarding_pool = await get_learning_pool()
            async with learning_onboarding_pool.acquire() as loconn:
                deleted = await loconn.execute(
                    'DELETE FROM learning.onboarding_state WHERE account_id = $1::uuid',
                    account_id
                )
                result['learning_onboarding_state'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, "learning.onboarding_state", e)
            result['learning_onboarding_state'] = 0
    else:
        result['learning_onboarding_state'] = 0

    # WP-602 F18: the stage evaluator's nightly answers, keyed by account_id. The table belongs to the
    # platform (neon-migrations 334), so a database without it holds no such rows: skip, not a failure.
    result['learning_stage_requirement_check'] = 0
    if account_id:
        try:
            learning_checks_pool = await get_learning_pool()
            async with learning_checks_pool.acquire() as checksconn:
                deleted = await checksconn.execute(
                    'DELETE FROM learning.stage_requirement_check WHERE account_id = $1::uuid',
                    account_id
                )
                result['learning_stage_requirement_check'] = _parse_delete_count(deleted)
        except asyncpg.exceptions.UndefinedTableError:
            logger.warning("[DELETE] learning.stage_requirement_check does not exist, skipping")
        except Exception as e:
            _record_required_cleanup_failure(failures, "learning.stage_requirement_check", e)

    # WP-253 lift-and-shift: discourse_accounts (основной пул, выше) → club_account
    # (community пул) — ключ chat_id напрямую, без account_id (db/queries/discourse.py).
    try:
        from db.connection import get_community_pool
        community_pool = await get_community_pool()
        async with community_pool.acquire() as commconn:
            deleted = await commconn.execute(
                'DELETE FROM public.club_account WHERE chat_id = $1', chat_id
            )
            result['community_club_account'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "community.club_account", e)
        result['community_club_account'] = 0

    # WP-253 lift-and-shift (8 мая 2026): channel_monitor/channel_mention_log
    # переехали в publication Neon БД под singular-именами — см.
    # db/queries/channels.py. Legacy plural-таблицы в основном пуле (выше)
    # почти наверняка пусты после миграции, но чистим на всякий случай —
    # реальные данные живут здесь.
    try:
        from db.connection import get_publication_pool
        pub_pool = await get_publication_pool()
        async with pub_pool.acquire() as pubconn:
            deleted = await pubconn.execute(
                'DELETE FROM public.channel_monitor WHERE chat_id = $1', chat_id
            )
            result['publication_channel_monitor'] = _parse_delete_count(deleted)
            deleted = await pubconn.execute(
                'DELETE FROM public.channel_mention_log WHERE mentioned_chat_id = $1', chat_id
            )
            result['publication_channel_mention_log'] = _parse_delete_count(deleted)
            # Same WP-253 migration, same pool/connection: published_post/scheduled_post
            # (db/queries/discourse.py) — the user's actual authored blog content.
            deleted = await pubconn.execute(
                'DELETE FROM public.published_post WHERE chat_id = $1', chat_id
            )
            result['publication_published_post'] = _parse_delete_count(deleted)
            deleted = await pubconn.execute(
                'DELETE FROM public.scheduled_post WHERE chat_id = $1', chat_id
            )
            result['publication_scheduled_post'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "publication", e)
        result['publication_channel_monitor'] = 0
        result['publication_channel_mention_log'] = 0
        result['publication_published_post'] = 0
        result['publication_scheduled_post'] = 0

    # WP-253 lift-and-shift: lead.conversion_event (db/queries/conversion.py) — ключ chat_id.
    try:
        from db.connection import get_lead_pool
        lead_pool = await get_lead_pool()
        async with lead_pool.acquire() as leadconn:
            deleted = await leadconn.execute(
                'DELETE FROM public.conversion_event WHERE chat_id = $1', chat_id
            )
            result['lead_conversion_event'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "lead.conversion_event", e)
        result['lead_conversion_event'] = 0

    # WP-253 lift-and-shift: training_setting/training_child живут в reference БД
    # (db/queries/training.py) — ключ chat_id. training_child хранит имя ребёнка.
    try:
        from db.connection import get_reference_pool
        reference_pool = await get_reference_pool()
        async with reference_pool.acquire() as refconn:
            deleted = await refconn.execute(
                'DELETE FROM public.training_setting WHERE chat_id = $1', chat_id
            )
            result['reference_training_setting'] = _parse_delete_count(deleted)
            deleted = await refconn.execute(
                'DELETE FROM public.training_child WHERE chat_id = $1', chat_id
            )
            result['reference_training_child'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "reference.training", e)
        result['reference_training_setting'] = 0
        result['reference_training_child'] = 0

    # WP-268 Phase 3 Block 1: fsm_states живёт в отдельной БД (FSM_URL, Railway-local Postgres)
    try:
        from db.connection import get_fsm_pool
        fsm_pool = await get_fsm_pool()
        async with fsm_pool.acquire() as fconn:
            deleted = await fconn.execute(
                'DELETE FROM public.fsm_states WHERE chat_id = $1', chat_id
            )
            result['fsm_states'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "fsm.fsm_states", e)
        result['fsm_states'] = 0

    # WP-268 Phase 3 Block 2: qa_history + feedback_triage живут в journal БД
    try:
        from db.connection import get_journal_pool
        journal_pool = await get_journal_pool()
        async with journal_pool.acquire() as jconn:
            # feedback_triage сначала (FK на qa_history)
            deleted = await jconn.execute(
                'DELETE FROM public.feedback_triage WHERE chat_id = $1', chat_id
            )
            result['feedback_triage'] = _parse_delete_count(deleted)
            deleted = await jconn.execute(
                'DELETE FROM public.qa_history WHERE chat_id = $1', chat_id
            )
            result['qa_history'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "journal", e)
        result['feedback_triage'] = 0
        result['qa_history'] = 0

    # WP-268 Phase 5 G5 + WP-253: learning pool — answers, feed, marathon
    try:
        learning_pool = await get_learning_pool()
        async with learning_pool.acquire() as lconn:
            # feed_sessions зависит от feed_weeks (FK week_id) — удалять первой
            deleted = await lconn.execute(
                '''DELETE FROM public.feed_sessions
                   WHERE week_id IN (SELECT id FROM public.feed_weeks WHERE chat_id = $1)''',
                chat_id
            )
            result['feed_sessions'] = _parse_delete_count(deleted)
            for table in (
                'feed_weeks', 'marathon_content', 'answers', 'activity_log', 'assessments',
                # WP-253 lift-and-shift: training_progress/training_attempt (db/queries/training.py)
                'training_progress', 'training_attempt',
            ):
                # Bug fix (2026-09-02, found verifying WP-554/learning.cp_assessments):
                # all seven tables physically live in the PUBLIC schema of this same
                # learning-pool database, not under a "learning" schema -- confirmed
                # live (to_regclass) for every one of them. The old 'learning.' prefix
                # made every DELETE in this loop raise UndefinedTableError on the
                # first iteration, which the single try/except around the whole block
                # (below) turned into a required-leg failure for every real call.
                deleted = await lconn.execute(
                    _delete_from_sql('public.' + table, 'chat_id = $1'), chat_id
                )
                result[table] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "learning", e)

    # WP-554 Ф12: bot-written learning tables the block above does not cover. One
    # acquire and one required-leg component per table: a failure names its table.
    for schema, table, column in LEARNING_CHAT_TABLES:
        try:
            learning_chat_pool = await get_learning_pool()
            async with learning_chat_pool.acquire() as lcconn:
                deleted = await lcconn.execute(
                    _delete_from_sql(f'{schema}.{table}', f'{column} = $1'), chat_id
                )
            result[f'learning_{table}'] = _parse_delete_count(deleted)
        except Exception as e:
            _record_required_cleanup_failure(failures, f"learning.{table}", e)
            result[f'learning_{table}'] = 0

    # WP-268 Phase 5 G5 Tier2: user_sessions вынесены в health BD
    # WP-253 G4 (8 мая): + request_traces переехал в health (writer core/tracing.py)
    try:
        health_pool = await get_health_pool()
        async with health_pool.acquire() as hconn:
            deleted = await hconn.execute(
                'DELETE FROM public.user_sessions WHERE chat_id = $1', chat_id
            )
            result['user_sessions'] = _parse_delete_count(deleted)
            deleted = await hconn.execute(
                'DELETE FROM public.request_traces WHERE user_id = $1', chat_id
            )
            result['request_traces'] = _parse_delete_count(deleted)
    except Exception as e:
        _record_required_cleanup_failure(failures, "health", e)
        result['user_sessions'] = 0
        result['request_traces'] = 0

    # WP-554 Ф11: identity-финализатор. `not failures` gate — ory_identity
    # остаётся резолвируемым (см. account_id lookup выше) для повторной
    # попытки, если любая предыдущая нога упала. result.update() только
    # после commit — rollback не должен оставлять в result чужие счётчики.
    # "нет ory_identity" после удаления различим через отметку WP-554 F17
    # (record_erasure в начале функции).
    if not failures:
        try:
            from db.connection import get_persona_pool
            persona_result: dict[str, int] = {}
            persona_pool = await get_persona_pool()
            async with persona_pool.acquire() as pconn:
                async with pconn.transaction():
                    deleted = await pconn.execute(
                        'DELETE FROM public.bot_profile WHERE chat_id = $1 OR account_id = $2',
                        chat_id, account_id,
                    )
                    persona_result['persona_bot_profile'] = _parse_delete_count(deleted)
                    if account_id:
                        deleted = await pconn.execute(
                            'DELETE FROM public.consent_grants WHERE account_id = $1', account_id
                        )
                        persona_result['persona_consent_grants'] = _parse_delete_count(deleted)
                        deleted = await pconn.execute(
                            'DELETE FROM public.ory_identity WHERE account_id = $1', account_id
                        )
                        persona_result['persona_ory_identity'] = _parse_delete_count(deleted)
            result.update(persona_result)
        except Exception as e:
            _record_required_cleanup_failure(failures, "persona.identity_finalizer", e)

    total = sum(result.values())
    logger.info(
        "[DELETE] completed %d row deletions across %d counters; failed legs=%d",
        total,
        len(result),
        len(failures),
    )
    if failures:
        raise IncompleteUserDataDeletion(failures, result)
    return result


async def reset_learning_data(chat_id: int) -> dict:
    """Сброс учебных данных с сохранением профиля.

    Сохраняет: name, occupation, interests, motivation, goals, language,
    schedule_time, subscriptions, github/DT подключения, onboarding_completed.

    Сбрасывает: марафон, лента, ответы, пре-генерированный контент,
    активность, оценки, FSM state.

    Returns: dict с количеством удалённых строк по таблицам.
    """
    pool = await get_pool()
    result = {}

    async with pool.acquire() as conn:
        async with conn.transaction():
            # WP-253: feed_week/feed_session/marathon_content → learning pool (см. ниже)
            # Сбрасываем поля прогресса в user_state (профиль в users сохраняется)
            await conn.execute('''
                UPDATE development.user_state SET
                    marathon_status = 'not_started',
                    marathon_start_date = NULL,
                    marathon_paused_at = NULL,
                    current_topic_index = 0,
                    completed_topics = '[]',
                    topics_today = 0,
                    last_topic_date = NULL,
                    complexity_level = 1,
                    topics_at_current_complexity = 0,
                    feed_status = 'not_started',
                    feed_started_at = NULL,
                    active_days_total = 0,
                    active_days_streak = 0,
                    longest_streak = 0,
                    last_active_date = NULL,
                    assessment_state = NULL,
                    assessment_date = NULL,
                    stats_reset_date = NULL,
                    current_state = NULL,
                    current_context = '{}',
                    updated_at = NOW()
                WHERE chat_id = $1
            ''', chat_id)
            result['user_state_reset'] = 1

    # WP-268 Phase 3 Block 1: fsm_states теперь в отдельной БД (FSM_URL, Railway-local)
    try:
        from db.connection import get_fsm_pool
        fsm_pool = await get_fsm_pool()
        async with fsm_pool.acquire() as fconn:
            deleted = await fconn.execute(
                'DELETE FROM public.fsm_states WHERE chat_id = $1', chat_id
            )
            result['fsm_states'] = _parse_delete_count(deleted)
    except Exception as e:
        logger.warning(f"[RESET] fsm_states cleanup failed: {e}")
        result['fsm_states'] = 0

    # WP-268 Phase 5 G5 + WP-253: learning pool — answers, feed, marathon
    try:
        learning_pool = await get_learning_pool()
        async with learning_pool.acquire() as lconn:
            # feed_sessions зависит от feed_weeks (FK week_id) — удалять первой
            deleted = await lconn.execute(
                '''DELETE FROM public.feed_sessions
                   WHERE week_id IN (SELECT id FROM public.feed_weeks WHERE chat_id = $1)''',
                chat_id
            )
            result['feed_sessions'] = _parse_delete_count(deleted)
            for table in ('feed_weeks', 'marathon_content', 'answers', 'activity_log', 'assessments'):
                # Bug fix (2026-09-02, same class as delete_all_user_data() fix
                # d4432494): these tables physically live in the PUBLIC schema
                # of this learning-pool database, not under a "learning" schema.
                deleted = await lconn.execute(
                    _delete_from_sql('public.' + table, 'chat_id = $1'), chat_id
                )
                result[table] = _parse_delete_count(deleted)
    except Exception as e:
        logger.warning(f"[RESET] learning cleanup failed: {e}")

    total = sum(result.values())
    logger.info(f"[RESET] user {chat_id}: learning data reset, {total} rows affected across {len(result)} tables")
    return result


def _parse_delete_count(status_str: str) -> int:
    """Извлечь количество из строки 'DELETE N'."""
    try:
        return int(status_str.split()[-1])
    except (ValueError, IndexError):
        return 0
