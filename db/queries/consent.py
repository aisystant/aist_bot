"""
WP-188 Ф17: запросы к learning.tracking_consent (writer-pool consent_writer).

Контракт:
- Source-of-truth: learning.tracking_consent (миграция 109).
- Writer: роль consent_writer (миграция 113), BYPASSRLS → ОБЯЗАТЕЛЕН явный WHERE account_id.
- account_id = Ory UUID (resolve через helpers.dual_write.resolve_ory_id_from_chat).
- Scopes (default): {stage_evaluation, club_activity}.

L2-PRIVACY: см. lessons_privacy_layer2_required.md — BYPASSRLS делает RLS декоративной,
explicit SQL фильтр обязателен. Все запросы здесь параметризуют account_id.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional, TypedDict
from uuid import uuid4

from db.connection import get_consent_pool

logger = logging.getLogger(__name__)

DEFAULT_SCOPE = ["stage_evaluation", "club_activity"]

# In-process cache for typing_tracking consent status.
# Consent changes are rare (user toggles in /settings), so a simple dict is sufficient.
# Full clear at limit — same pattern as _ory_cache in helpers/dual_write.py.
_consent_cache: dict[str, bool] = {}
_CONSENT_CACHE_LIMIT = 5000


def generate_consent_event_id() -> str:
    """Создать случайный идентификатор consent-события без связи с PII."""
    return str(uuid4())


def invalidate_consent_cache(account_id: str) -> None:
    _consent_cache.pop(account_id, None)


class ConsentRow(TypedDict):
    account_id: str
    opt_in: bool
    scope: list[str]
    opted_at: datetime


async def get_consent(account_id: str) -> Optional[ConsentRow]:
    """Current consent of account_id.

    A tracking_consent row decides when present (including a refusal, opt_in=false).
    Without one, an active data_analysis grant in learning.consent_grant counts: from
    WP-457 F10 to WP-578 F29 accepting consent wrote only there (55 accounts on
    30.11.2026), and without this branch the bot treated them as not consenting.

    Returns:
        ConsentRow, or None when neither table holds a consent.
    """
    row = await _get_tracking_consent(account_id)
    if row is not None:
        return row
    return await _consent_from_data_analysis_grant(account_id)


async def has_tracking_opt_out(account_id: str) -> bool:
    """Explicit refusal (tracking_consent row with opt_in=false), legacy table only.

    For the event-write filter: every refusal is written to tracking_consent
    (opt_out_consent, revoke_consent), so a consent_grant query per event is not needed.
    """
    row = await _get_tracking_consent(account_id)
    return row is not None and not row["opt_in"]


async def _get_tracking_consent(account_id: str) -> Optional[ConsentRow]:
    pool = await get_consent_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT account_id::text, opt_in, scope, opted_at "
            "FROM learning.tracking_consent "
            "WHERE account_id = $1::uuid",
            account_id,
        )
    if row is None:
        return None
    return ConsentRow(
        account_id=row["account_id"],
        opt_in=row["opt_in"],
        scope=list(row["scope"] or []),
        opted_at=row["opted_at"],
    )


async def _consent_from_data_analysis_grant(account_id: str) -> Optional[ConsentRow]:
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        granted_at = await conn.fetchval(
            """
            SELECT granted_at FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = 'data_analysis'
              AND granted = true AND revoked_at IS NULL
            ORDER BY granted_at DESC NULLS LAST
            LIMIT 1
            """,
            account_id,
        )
    if granted_at is None:
        return None
    return ConsentRow(
        account_id=account_id,
        opt_in=True,
        scope=list(DEFAULT_SCOPE),
        opted_at=granted_at,
    )


async def opt_out_consent(account_id: str, scope: list[str]) -> ConsentRow:
    """Opt-out: a refusal row in tracking_consent and a revoked data_analysis grant.

    The nightly stage recount (activity-hub stage_evaluator) takes consent from
    consent_grant; without the revoke an opt-out in the bot would not stop it.
    learning-context-service rejects revokes (grant_consent requires agreed=true),
    so this writes directly, as revoke_consent already does. One transaction: a
    refusal row without the revoke could not be retried (the handlers then answer
    "already revoked").
    """
    pool = await get_consent_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """UPDATE learning.consent_grant
                   SET granted = FALSE, revoked_at = NOW()
                   WHERE account_id = $1::uuid AND scope = 'data_analysis'
                     AND granted = TRUE AND revoked_at IS NULL""",
                account_id,
            )
            # L2-PRIVACY: account_id is the PRIMARY KEY, ON CONFLICT hits the same row.
            row = await conn.fetchrow(
                """INSERT INTO learning.tracking_consent (account_id, opt_in, scope, opted_at)
                   VALUES ($1::uuid, FALSE, $2, NOW())
                   ON CONFLICT (account_id) DO UPDATE
                       SET opt_in = FALSE,
                           scope = EXCLUDED.scope,
                           opted_at = COALESCE(tracking_consent.opted_at, EXCLUDED.opted_at)
                   RETURNING account_id::text, opt_in, scope, opted_at""",
                account_id,
                scope,
            )
    logger.info("[consent] opt-out scope_count=%d", len(scope))
    return ConsentRow(
        account_id=row["account_id"],
        opt_in=row["opt_in"],
        scope=list(row["scope"] or []),
        opted_at=row["opted_at"],
    )


async def set_consent(
    account_id: str,
    opt_in: bool = True,
    scope: Optional[list[str]] = None,
) -> ConsentRow:
    """UPSERT consent для account_id.

    GDPR-аудит: opted_at = метка ПЕРВОГО согласия, никогда не обновляется (COALESCE).
    При повторном opt-in после opt-out первая дата сохраняется как аудит-след.
    """
    pool = await get_consent_pool()
    effective_scope = scope if scope is not None else DEFAULT_SCOPE
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            -- L2-PRIVACY: account_id — PRIMARY KEY, ON CONFLICT резолвится в ту же строку
            -- по определению; cross-account запись физически невозможна (не требуется
            -- explicit WHERE для UPDATE-branch). Соответствует контракту BYPASSRLS-роли.
            --
            -- GDPR audit: opted_at — метка первого согласия. Сохраняется через COALESCE
            -- при последующих изменениях (opt-out, повторный opt-in). Если потребуется
            -- разделить «первый opt-in» и «последнее изменение» — отдельная колонка
            -- revoked_at + миграция.
            INSERT INTO learning.tracking_consent (account_id, opt_in, scope, opted_at)
            VALUES ($1::uuid, $2, $3, NOW())
            ON CONFLICT (account_id) DO UPDATE
                SET opt_in = EXCLUDED.opt_in,
                    scope = EXCLUDED.scope,
                    opted_at = COALESCE(tracking_consent.opted_at, EXCLUDED.opted_at)
            RETURNING account_id::text, opt_in, scope, opted_at
            """,
            account_id,
            opt_in,
            effective_scope,
        )
    logger.info(
        "[consent] set opt_in=%s scope_count=%d",
        opt_in,
        len(effective_scope),
    )
    return ConsentRow(
        account_id=row["account_id"],
        opt_in=row["opt_in"],
        scope=list(row["scope"] or []),
        opted_at=row["opted_at"],
    )


async def count_practice_events_30d(account_id: str) -> dict[str, int]:
    """Количество событий practice/learning за 30 дней — для понимания «насколько активен пользователь».

    Используется в /consent status: если события = 0, бот объясняет почему
    ступень в /me будет 0 даже после opt_in.

    Читаем через тот же _consent_pool — роль consent_writer имеет SELECT на
    learning.tracking_consent, но на public.domain_event нет. Нужен learning-pool.
    """
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT
                COUNT(*) FILTER (WHERE activity_domain = 'practice') AS practice,
                COUNT(*) FILTER (WHERE activity_domain = 'learning') AS learning
               FROM public.domain_event
               WHERE account_id = $1::uuid
                 AND occurred_at >= NOW() - INTERVAL '30 days'""",
            account_id,
        )
    return {"practice": int(row["practice"] or 0), "learning": int(row["learning"] or 0)}


async def revoke_consent(account_id: str) -> bool:
    """Отзыв согласия: consent_grant помечается отозванным, tracking_consent хранит отказ.

    WP-457 Ф10: обе таблицы должны отражать отзыв согласия. RLS-политики читают consent_grant.

    WP-5 Ф74 (11.11.2026): legacy-строка больше не удаляется, а остаётся с opt_in=false
    и пустым scope. Удаление стирало единственный след отказа у тех, у кого не было
    строк consent_grant: сборщик двойника, считающий подписчиков согласившимися,
    снова начал бы их учитывать, а запись событий (db/queries/events.py) после
    удаления строки снова шла. Строка отказа — только account_id и «нет», без данных.
    Все читатели get_consent() трактуют opt_in=false так же, как отсутствие строки.

    Returns:
        True, если до отзыва было активное согласие хотя бы в одной таблице.
    """
    pool = await get_consent_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Обновить новую таблицу consent_grant (WP-316 Ф9): все scope для этого user
            updated_grant = await conn.execute(
                """UPDATE learning.consent_grant
                   SET granted = FALSE, revoked_at = NOW()
                   WHERE account_id = $1::uuid AND granted = TRUE""",
                account_id,
            )
            had_legacy_opt_in = await conn.fetchval(
                "SELECT opt_in FROM learning.tracking_consent WHERE account_id = $1::uuid FOR UPDATE",
                account_id,
            )
            # L2-PRIVACY: account_id — PRIMARY KEY, ON CONFLICT резолвится в ту же строку.
            await conn.execute(
                """INSERT INTO learning.tracking_consent (account_id, opt_in, scope, opted_at)
                   VALUES ($1::uuid, FALSE, '{}'::text[], NOW())
                   ON CONFLICT (account_id) DO UPDATE
                       SET opt_in = FALSE,
                           scope = '{}'::text[],
                           opted_at = COALESCE(tracking_consent.opted_at, EXCLUDED.opted_at)""",
                account_id,
            )

    # asyncpg execute() возвращает строку "UPDATE N"; последний токен = число строк
    updated_rows = int(updated_grant.split()[-1])
    success = updated_rows > 0 or bool(had_legacy_opt_in)
    invalidate_consent_cache(account_id)

    logger.info(
        "[consent] revoke consent_grant_rows=%d legacy_was_opt_in=%s",
        updated_rows,
        bool(had_legacy_opt_in),
    )
    return success


# WP-316 Ф9: versioned consent_grant (learning.consent_grant)

async def get_consent_grant(account_id: str, scope: str) -> bool:
    """Проверить, есть ли активный consent для scope.

    Returns:
        True если granted=True и revoked_at IS NULL.
    """
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT granted FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = $2
              AND granted = true AND revoked_at IS NULL
            ORDER BY granted_at DESC
            LIMIT 1
            """,
            account_id,
            scope,
        )
    return row is not None and row["granted"] is True


async def has_subscription_consent(account_id: str) -> bool:
    """True when the nightly job holds an active subscription-based grant (WP-602 F16.4)."""
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT 1 FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = 'data_analysis'
              AND interface = 'subscription'
              AND granted = true AND revoked_at IS NULL
            LIMIT 1
            """,
            account_id,
        )
    return row is not None


async def set_consent_grant(
    account_id: str,
    scope: str,
    granted: bool,
    consent_version: str = "v1.0",
    interface: str = "bot",
) -> None:
    """UPSERT consent_grant для scope.

    При отзыве (granted=False) — обновляем revoked_at.
    """
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        if granted:
            await conn.execute(
                """
                INSERT INTO learning.consent_grant (
                    account_id, scope, granted, consent_version, granted_at, interface
                ) VALUES ($1::uuid, $2, true, $3, NOW(), $4)
                ON CONFLICT (account_id, scope, consent_version) DO UPDATE
                    SET granted = true,
                        revoked_at = NULL,
                        granted_at = NOW()
                """,
                account_id,
                scope,
                consent_version,
                interface,
            )
        else:
            await conn.execute(
                """
                UPDATE learning.consent_grant
                SET granted = false, revoked_at = NOW()
                WHERE account_id = $1::uuid AND scope = $2
                  AND granted = true AND revoked_at IS NULL
                """,
                account_id,
                scope,
            )
    if scope == "typing_tracking":
        invalidate_consent_cache(account_id)
    logger.info(
        "[consent_grant] set scope=%s granted=%s",
        scope,
        granted,
    )
    _post_consent_event(account_id, scope, granted, consent_version)


def _post_consent_event(account_id: str, scope: str, granted: bool, consent_version: str) -> None:
    """WP-457 Ф10 (consent write-path fix): a consent writer must leave the transition in the
    journal (public.domain_event), otherwise a grant/revoke has no auditable trace. Fire-and-forget,
    the same pattern as db/queries/events.py:log_event (a dual-write failure does not block)."""
    try:
        from helpers.dual_write import post_event
        asyncio.create_task(post_event(
            source="aist-bot",
            external_id=generate_consent_event_id(),
            event_type="consent_granted",
            schema_version="v1",
            occurred_at=datetime.utcnow(),
            account_id=account_id,
            payload={"scope": scope, "granted": granted, "consent_version": consent_version},
        ))
    except Exception as exc:
        logger.warning(f"[consent_grant] dual-write task schedule failed: {exc}")


# WP-578 Ф29 (решение пилота 04.12, вариант Б′): один переключатель «показ наставнику потока».
# Широкая область mentor_stream_view: по умолчанию показ включён (участие в чате потока —
# согласие); отказ = записи области есть, и ни одна не действует; записей нет = показ.
# Отказ скрывает от наставников всё (ступень, самооценку, активность, Чек-лист) — это читает
# функция mentor_read.participant_progress (neon-migrations, часть G). Узкая область
# mentor_self_assessment живёт отдельно и сюда не превращается. Правило записи то же, что у
# learning-context-service (src/mentor-consent.ts): отказ закрывает все версии и всегда
# оставляет строку-отказ, иначе «нет записей» прочиталось бы как показ.
MENTOR_STREAM_VIEW_SCOPE = "mentor_stream_view"
MENTOR_SELF_ASSESSMENT_SCOPE = "mentor_self_assessment"
MENTOR_CONSENT_VERSION = "v1.0"


class MentorViewState(TypedDict):
    hidden: bool
    """Широкий отказ: наставники потока не видят ничего."""
    self_assessment_hidden: bool
    """Узкий отказ, данный раньше: скрыта только самооценка (действует и при включённом показе)."""


def _refused(rows: list, scope: str) -> bool:
    """Записи области есть, и ни одна не действует."""
    scoped = [r for r in rows if r["scope"] == scope]
    return bool(scoped) and not any(r["active"] for r in scoped)


async def get_mentor_view_state(account_id: str) -> MentorViewState:
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT scope, (granted AND revoked_at IS NULL) AS active
            FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = ANY($2::text[])
            """,
            account_id,
            [MENTOR_STREAM_VIEW_SCOPE, MENTOR_SELF_ASSESSMENT_SCOPE],
        )
    return MentorViewState(
        hidden=_refused(rows, MENTOR_STREAM_VIEW_SCOPE),
        self_assessment_hidden=_refused(rows, MENTOR_SELF_ASSESSMENT_SCOPE),
    )


class StreamViewNotEnabled(Exception):
    """Отказ записать нельзя: функция наставника ещё не скрывает отказавшихся (часть G не применена)."""


async def _stream_view_reader_ready(conn) -> bool:
    """Часть G применена: mentor_read.participant_progress несёт пометку hiddenByParticipant.

    До неё отказ сохранился бы, но ничего не скрыл бы, поэтому бот его не записывает.
    """
    return bool(await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'mentor_read' AND p.proname = 'participant_progress'
              AND p.prosrc LIKE '%hiddenByParticipant%'
        )
        """
    ))


async def _write_default_on_grant(conn, account_id: str, scope: str, granted: bool) -> None:
    """Write a scope that is on by default: no rows = on, rows with none active = refused.

    A refusal always leaves a row, otherwise "no rows" would read as consent. An
    accept keeps an active grant of any version (a bulk grant has its own one): the
    table allows one active row per account and scope.
    """
    if granted:
        await conn.execute(
            """
            INSERT INTO learning.consent_grant (
                account_id, scope, granted, consent_version, granted_at, interface
            )
            SELECT $1::uuid, $2, true, $3, NOW(), 'bot'
            WHERE NOT EXISTS (
                SELECT 1 FROM learning.consent_grant
                WHERE account_id = $1::uuid AND scope = $2 AND granted AND revoked_at IS NULL
            )
            ON CONFLICT (account_id, scope, consent_version) DO UPDATE
                SET granted = true,
                    revoked_at = NULL,
                    granted_at = NOW()
            """,
            account_id,
            scope,
            MENTOR_CONSENT_VERSION,
        )
        return
    await conn.execute(
        """
        UPDATE learning.consent_grant
        SET granted = false, revoked_at = NOW()
        WHERE account_id = $1::uuid AND scope = $2 AND revoked_at IS NULL
        """,
        account_id,
        scope,
    )
    await conn.execute(
        """
        INSERT INTO learning.consent_grant (
            account_id, scope, granted, consent_version, revoked_at, interface
        ) VALUES ($1::uuid, $2, false, $3, NOW(), 'bot')
        ON CONFLICT (account_id, scope, consent_version) DO NOTHING
        """,
        account_id,
        scope,
        MENTOR_CONSENT_VERSION,
    )


# WP-578 F33 (pilot decisions 21.11, 27.09 and 29.12.2026): taking part in the stream
# group is the consent to keep the messages for the mentor; only a refusal stops it.
MENTOR_ARCHIVE_SCOPES = ("mentor_archive_dm", "mentor_archive_group")
_FULL_REVOKE_TRACE_SCOPES = ("data_analysis", "stage_evaluation", "activity_tracking")


async def is_mentor_archive_refused(account_id: str, scope: str) -> bool:
    """True when the participant refused to have the text of this scope kept.

    The scope's own rows decide. Without them a full /consent revoke counts as a
    refusal: it leaves opt_in=false with an empty scope in tracking_consent (an
    opt-out of activity tracking keeps its scope and does not concern the archive).
    Before 11.11.2026 a full revoke deleted that row, so with no row the revoked
    base grants are the only trace left.
    """
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        granted = await conn.fetchval(
            """
            SELECT bool_or(granted AND revoked_at IS NULL)
            FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = $2
            """,
            account_id,
            scope,
        )
        base_granted = await conn.fetchval(
            """
            SELECT bool_or(granted AND revoked_at IS NULL)
            FROM learning.consent_grant
            WHERE account_id = $1::uuid AND scope = ANY($2::text[])
            """,
            account_id,
            list(_FULL_REVOKE_TRACE_SCOPES),
        )
    if granted is not None:
        return not granted
    tracking = await _get_tracking_consent(account_id)
    if tracking is not None:
        return not tracking["opt_in"] and not tracking["scope"]
    return base_granted is False


async def set_mentor_archive_consent(account_id: str, granted: bool) -> None:
    """Keep or stop keeping the participant's texts, group and DM in one transaction."""
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            for scope in MENTOR_ARCHIVE_SCOPES:
                await _write_default_on_grant(conn, account_id, scope, granted)
    for scope in MENTOR_ARCHIVE_SCOPES:
        logger.info("[consent_grant] set scope=%s granted=%s", scope, granted)
        _post_consent_event(account_id, scope, granted, MENTOR_CONSENT_VERSION)


async def set_mentor_stream_view(account_id: str, shown: bool) -> None:
    """Показывать (shown=True) или не показывать наставнику потока данные участника.

    Raises:
        StreamViewNotEnabled: отказ до применения части G (ничего не записано).
    """
    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # The probe answers for the same transaction the write lands in; raising rolls it back.
            if not shown and not await _stream_view_reader_ready(conn):
                raise StreamViewNotEnabled()
            await _write_default_on_grant(conn, account_id, MENTOR_STREAM_VIEW_SCOPE, shown)
    logger.info("[consent_grant] set scope=%s granted=%s", MENTOR_STREAM_VIEW_SCOPE, shown)
    _post_consent_event(account_id, MENTOR_STREAM_VIEW_SCOPE, shown, MENTOR_CONSENT_VERSION)


async def is_typing_tracking_disabled(account_id: str) -> bool:
    """Пользователь явно отказался от учёта набора текста.

    Default = enabled (нет строки). True только если последняя запись = revoked (granted=false).
    granted=false всегда сопровождается revoked_at IS NOT NULL (см. set_consent_grant UPDATE path).

    Result is cached in-process; invalidated by set_consent_grant when scope='typing_tracking'.
    """
    if account_id in _consent_cache:
        return _consent_cache[account_id]

    from db.connection import get_learning_pool
    pool = await get_learning_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id FROM learning.consent_grant "
            "WHERE account_id = $1::uuid AND scope = 'typing_tracking' "
            "  AND granted = false AND revoked_at IS NOT NULL "
            "ORDER BY granted_at DESC LIMIT 1",
            account_id,
        )
    result = row is not None
    if len(_consent_cache) >= _CONSENT_CACHE_LIMIT:
        _consent_cache.clear()
    _consent_cache[account_id] = result
    return result
