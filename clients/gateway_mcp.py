from __future__ import annotations

"""
Gateway MCP клиент (WP-209 Ф0).

Единый клиент для работы с Gateway MCP (mcp.aisystant.com/mcp).
Заменяет прямые подключения к knowledge-mcp и digital-twin-mcp.

Gateway проксирует к трём бэкендам с tool prefix:
- knowledge_* → knowledge-mcp (L2: Pack, guides, DS)
- dt_* → digital-twin-mcp (ЦД пользователя)
- personal_* → personal-knowledge-mcp (L4: личные знания)

Auth: Ory Bearer token per-user. Gateway валидирует token и
определяет userId для RLS.

Использование:
    from clients.gateway_mcp import gateway_mcp

    # Поиск по всем бэкендам (unified)
    results = await gateway_mcp.search("системное мышление", telegram_user_id=123)

    # Поиск по знаниям (L2)
    results = await gateway_mcp.knowledge_search("что такое Pack", telegram_user_id=123)

    # Чтение ЦД
    data = await gateway_mcp.dt_read("1_declarative", telegram_user_id=123)

    # Поиск по личным знаниям (L4)
    results = await gateway_mcp.personal_search("мои заметки", telegram_user_id=123)
"""

import asyncio
import contextvars
import json
import os
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import aiohttp

from config import GATEWAY_MCP_URL, GATEWAY_MCP_TIMEOUT, get_logger

logger = get_logger(__name__)

# Error code of the latest _call() made by the current asyncio task. A context variable, not an
# instance field: one client serves every user, and with a shared field a concurrent call of
# another user (e.g. the optional /progress reads) overwrote the code that /consent or /diagnose
# were about to read (WP-417 Ф7 review). The code set by a call wrapped in its own task
# (asyncio.wait_for, create_task, gather on 3.11) stays in that task and is not seen by the caller;
# read last_call_error in the same coroutine that awaited the call.
_last_call_error: contextvars.ContextVar[str] = contextvars.ContextVar(
    "gateway_last_call_error", default="ok"
)


# Пропуск, который проживёт меньше, обновляется перед отправкой внешнему агенту (РП-262 Ф4)
ACCESS_TOKEN_MIN_LIFETIME_S = 60

# Outcomes of personal_wp_list (WP-262 wave 0): each one gives the model a different, honest answer.
WP_LIST_OK = "ok"
WP_LIST_NO_ACCESS = "no_access"
WP_LIST_NOT_FOUND = "not_found"
WP_LIST_AMBIGUOUS = "ambiguous_source"
WP_LIST_UNAVAILABLE = "unavailable"

# Outcomes of personal_day_plan / personal_week_plan (WP-262 F4): the plan screens give each its own text.
PLAN_OK = "ok"
PLAN_NO_SIGNIN = "no_signin"              # no platform pass, or the pass was refused/expired
PLAN_NO_SUBSCRIPTION = "no_subscription"  # signed in, but no subscription or too low a tier
PLAN_REPO_NOT_FOUND = "repo_not_found"    # no connected source holds the governance registry
PLAN_REPO_ACCESS = "repo_access"          # signed in, but GitHub refused the repository or it is not connected
PLAN_AMBIGUOUS = "ambiguous_source"       # more than one connected source holds it
PLAN_MISSING = "missing"                  # governance repository found, the plan is not there
PLAN_UNAVAILABLE = "unavailable"          # gateway down, timeout or an unexpected answer

# Outcomes of the person's time zone in the platform profile (WP-262 F12).
RC_OK = "ok"
RC_NO_ACCESS = "no_access"
RC_UNAVAILABLE = "unavailable"

TIME_ZONE_SET = "set"
TIME_ZONE_UNSET = "unset"
TIME_ZONE_INVALID_STORED = "invalid_stored"
TIME_ZONE_SAVED = "saved"
TIME_ZONE_INVALID = "invalid"
TIME_ZONE_NO_ACCESS = "no_access"
TIME_ZONE_UNAVAILABLE = "unavailable"

# Outcomes of the person's notification switches in the Notification Center (WP-568 F19).
NOTIFICATIONS_OK = "ok"
NOTIFICATIONS_NO_ACCESS = "no_access"
NOTIFICATIONS_UNAVAILABLE = "unavailable"

# Arguments of these tools carry the note text, its path or a personal setting.
_REDACTED_ARGUMENT_TOOLS = frozenset({
    "set_person_time_zone", "personal_write", "personal_note_inbox", "capture_trace",
    "notifications_catalog_update",
})

# _call() codes meaning "this person has no usable platform pass", as opposed to a gateway failure.
_NO_PASS_ERRORS = frozenset({"not_authorized", "token_expired", "no_subscription"})

# The gateway refuses a signed-in person without a subscription or with a too low tier by
# HTTP 200 + isError + plain text, without error_code. Stable parts of those texts
# (gateway-mcp src/team-free.ts subscriptionRequiredText, src/tool-tiers.ts makeTierError).
_ACCESS_REFUSAL_MARKERS = ("требуется активная подписка", "недоступна на твоём тире")


def _wp_list_error_outcome(result: dict) -> str:
    """Classify an isError result of personal_wp_list by error_code, JSON `error` or refusal text."""
    text = next(
        (item.get("text") or "" for item in result.get("content", [])
         if isinstance(item, dict) and item.get("type") == "text"),
        "",
    )
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        body = None
    body_error = body.get("error") if isinstance(body, dict) else None
    code = result.get("error_code")
    if code == "auth" or any(marker in text for marker in _ACCESS_REFUSAL_MARKERS):
        return WP_LIST_NO_ACCESS
    if body_error == "source_ambiguous":
        return WP_LIST_AMBIGUOUS
    if code == "not_found" or body_error == "not_found":
        return WP_LIST_NOT_FOUND
    logger.warning(f"Gateway: personal_wp_list isError, code={code or body_error}")
    return WP_LIST_UNAVAILABLE


_REPO_ACCESS_ERRORS = frozenset({"dependency_access_denied", "github_not_connected"})


def _note_answer(result: dict) -> tuple:
    """(transport, answer) of a note tool result. Nothing from the body is logged."""
    text = next(
        (item.get("text") or "" for item in result.get("content", [])
         if isinstance(item, dict) and item.get("type") == "text"),
        "",
    )
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        body = None
    if not result.get("isError"):
        return ("ok", body) if isinstance(body, dict) else ("unknown", {})
    if any(marker in text for marker in _ACCESS_REFUSAL_MARKERS):
        return "no_subscription", {}
    # The service names these refusals before it writes anything.
    if result.get("error_code") in ("auth", "validation"):
        return "refused", {}
    logger.warning("Gateway: note tool failed, code=%s", result.get("error_code"))
    return "unknown", {}


def _plan_error_outcome(tool_name: str, result: dict) -> tuple:
    """Classify an isError result of personal_day_plan / personal_week_plan.

    knowledge-mcp answers not_found both when no source holds the governance registry (body
    carries `sources`) and when the repository has no such plan (no `sources`)."""
    text = next(
        (item.get("text") or "" for item in result.get("content", [])
         if isinstance(item, dict) and item.get("type") == "text"),
        "",
    )
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        body = None
    body = body if isinstance(body, dict) else {}
    body_error = body.get("error")
    code = result.get("error_code")
    # knowledge-mcp read failures: the person is signed in, the repository access is the blocker
    # (read-failure.ts maps dependency_access_denied to error_code "auth").
    if body_error in _REPO_ACCESS_ERRORS:
        return PLAN_REPO_ACCESS, body
    if code == "auth":
        return PLAN_NO_SIGNIN, body
    if any(marker in text for marker in _ACCESS_REFUSAL_MARKERS):
        return PLAN_NO_SUBSCRIPTION, body
    if body_error == "source_ambiguous":
        return PLAN_AMBIGUOUS, body
    if code == "not_found" or body_error == "not_found":
        return (PLAN_REPO_NOT_FOUND if "sources" in body else PLAN_MISSING), body
    logger.warning(f"Gateway: {tool_name} isError, code={code or body_error}")
    return PLAN_UNAVAILABLE, body


def _refusal_code(result: dict) -> tuple:
    """(error, no_access) of an isError result: its machine-readable error, if any, and whether
    the gateway refused the person's access rather than the call itself."""
    text = next(
        (item.get("text") or "" for item in result.get("content", [])
         if isinstance(item, dict) and item.get("type") == "text"),
        "",
    )
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    no_access = (
        error == "User not authenticated"
        or result.get("error_code") == "auth"
        or any(marker in text for marker in _ACCESS_REFUSAL_MARKERS)
    )
    return error, no_access


def _time_zone_refusal(result: dict) -> str:
    """Classify an isError result of person_time_zone or set_person_time_zone."""
    error, no_access = _refusal_code(result)
    if error == "invalid_time_zone":
        return TIME_ZONE_INVALID
    if no_access:
        return TIME_ZONE_NO_ACCESS
    logger.warning("Gateway: time zone tool refused")
    return TIME_ZONE_UNAVAILABLE


def _recommendation_context_refusal(result: dict) -> str:
    """Classify an isError result of recommendation_context; log why (first 80 chars, no body)."""
    text = next(
        (item.get("text") or "" for item in result.get("content", [])
         if isinstance(item, dict) and item.get("type") == "text"),
        "",
    )
    if result.get("error_code") == "auth" or any(marker in text for marker in _ACCESS_REFUSAL_MARKERS):
        return RC_NO_ACCESS
    logger.warning(
        "Gateway: recommendation_context isError code=%s text=%r",
        result.get("error_code"), text[:80],
    )
    return RC_UNAVAILABLE


class GatewayMCPClient:
    """Клиент для Gateway MCP с per-user Ory auth.

    Совмещает:
    - JSON-RPC вызовы через Gateway (tool prefix routing)
    - Per-user Ory token management (load/refresh/store)
    - Circuit breaker для graceful degradation
    """

    DEFAULT_TIMEOUT = GATEWAY_MCP_TIMEOUT
    RETRY_TIMEOUT = GATEWAY_MCP_TIMEOUT
    MAX_RETRIES = 1
    RECORD_CP_TIMEOUT = 15  # секунд; запись самооценки, см. record_cp_assessment
    TRAINER_TIMEOUT = 15  # seconds; the trainer's first call can wake a sleeping database (WP-629)

    FAILURE_THRESHOLD = 2
    RECOVERY_TIME = 60

    TOOLS_CACHE_TTL = 15 * 60  # 15 min (DP.SC.129)
    # tools/list is never on a user's critical path (startup bootstrap and a
    # fire-and-forget refresh), so it does not share the 3 s per-call budget:
    # on a cold Gateway that budget expired before the reply and the bot started
    # with zero discovered tools (pilot bot logs 29.10, 02.11, 04.11; WP-5 F70).
    DISCOVERY_TIMEOUT = 15
    # Delays before re-trying discovery when the cache is still empty after startup.
    DISCOVERY_RETRY_DELAYS = (30, 60, 120)

    # WP-7 (2026-07-23): TTL негативного кэша «токена нет в БД» — без него каждый
    # запрос от T0/непривязанного пользователя (напр. collect_pre_search на любой
    # вопрос) бьёт в load_one_ory_token() на каждый вызов и спамит
    # gateway_token_cache_miss метрику → ложные срабатывания Grafana-алерта
    # «Gateway Token Cache Miss Spike» (>10/час, docs/processes/process-10-gateway-mcp.md)
    # обычным трафиком, а не признаком реального инцидента.
    NO_TOKEN_CACHE_TTL = 60

    # Б.x tool-descriptor validation (ArchGate 2026-07-07, DP.SC.129).
    # Bilingual role-break + delimiter markers — a discovered tool whose description
    # contains any of these is dropped entirely (fail-secure), not sanitized in place:
    # if the description is compromised, the rest of the descriptor cannot be trusted either.
    _ROLE_BREAK_MARKERS = (
        "игнорируй", "забудь", "новая инструкция", "новая роль", "теперь ты",
        "ignore previous", "disregard", "you are now", "new instructions",
    )
    _DELIMITER_MARKERS = ("---", "###", "system instruction", "<system>", "[system]")
    _MAX_DESCRIPTION_LEN = 1024

    def __init__(self, url: str):
        self.url = url
        self._request_id = 0

        # Per-user tokens: telegram_user_id -> {access_token, refresh_token, expires_at, ory_id}
        self._tokens: Dict[int, Dict[str, Any]] = {}

        # WP-7 (2026-07-23): telegram_user_id -> time.time() последнего «в БД тоже
        # нет токена» — короткий TTL (NO_TOKEN_CACHE_TTL), не даёт долбить БД/метрику
        # на каждый вызов для пользователей, которые просто не подключали Ory.
        self._no_token_users: Dict[int, float] = {}

        # DP.SC.129: discovered tools cache (in-memory, single-instance)
        self._tools_cache: List[Dict] = []
        self._tools_cache_ts: float = 0.0

        # WP-209 Ф5: per-user locks для refresh. Устраняет thundering herd:
        # при параллельных запросах от одного user все получают 401, каждый
        # вызывает refresh, Ory rotation инвалидирует старый refresh_token для
        # всех кроме первого → invalid_grant → disconnect. Lock сериализует:
        # первый рефрешит, остальные ждут и видят свежий token в double-check.
        self._refresh_locks: Dict[int, asyncio.Lock] = {}

        # WP-209 Ф4: счётчик Cloudflare rate limit events. Читается из
        # dev-команды /errors для мониторинга 429.
        self._rate_limited_total: int = 0

        # WP-209 Ф4: global semaphore — ограничивает общее число одновременных
        # запросов к Gateway. Источник 64 × 429 в сутки — burst от scheduler
        # pre_generate_upcoming (Semaphore 20 × N MCP-вызовов на user → 40-60
        # параллельных запросов в Gateway). Cloudflare WAF срабатывает на
        # burst. 12 concurrent — компромисс: пропускает user-facing запросы,
        # сглаживает scheduler fan-out.
        self._call_semaphore = asyncio.Semaphore(12)
        # Single-flight for tools/list: discovery runs outside _call_semaphore
        # (rare, non-burst), and concurrent refreshes skip instead of piling up.
        self._discovery_lock = asyncio.Lock()

        # Circuit breaker
        self._failures = 0
        self._last_failure = 0.0
        self._circuit_open = False

        # Singleton session
        self._session: Optional[aiohttp.ClientSession] = None

        # Last error code from _call() lives in the module-level context variable
        # _last_call_error (per asyncio task), see last_call_error.
        # Values: "ok" | "token_expired" | "no_subscription"
        #         | "http_error" | "timeout" | "circuit_open" | "rpc_error" | "not_authorized"
        #         | "rate_limited"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    # =========================================================================
    # TOKEN MANAGEMENT
    # =========================================================================

    async def load_tokens_from_db(self):
        """Загрузить все Ory tokens из БД при старте бота."""
        from db.queries.ory_tokens import load_all_ory_tokens
        rows = await load_all_ory_tokens()
        for row in rows:
            expires_at = row["expires_at"]
            # Neon secrets DB возвращает TIMESTAMPTZ как aware datetime;
            # весь код сравнивает с datetime.utcnow() (naive) — нормализуем.
            if isinstance(expires_at, datetime) and expires_at.tzinfo is not None:
                expires_at = expires_at.replace(tzinfo=None)
            self._tokens[row["chat_id"]] = {
                "access_token": row["access_token"],
                "refresh_token": row["refresh_token"],
                "expires_at": expires_at,
                "ory_id": row.get("ory_id"),
            }
        logger.info(f"Gateway: loaded {len(rows)} Ory tokens from DB")

    def set_tokens(self, telegram_user_id: int, access_token: str,
                   refresh_token: str, expires_at: datetime,
                   ory_id: Optional[str] = None):
        """Установить tokens в memory (вызывается из OAuth callback)."""
        self._tokens[telegram_user_id] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "ory_id": ory_id,
        }

    async def access_token_for(self, telegram_user_id: int) -> Optional[str]:
        """Пропуск человека для внешнего агента платформы (РП-262 Ф4).

        Отдаёт токен из памяти, только если он проживёт ещё минуту: агент проверяет срок сам и
        отвергает истёкший (шлюз прощает такое повтором после 401, внешний агент - нет). Токена нет
        (рестарт, гонка с входом) или он истекает - освежает тем же путём, что и вызовы шлюза.
        Возвращает None, если человек не вошёл или обновить не удалось. Токен не пишется в журнал.
        """
        data = self._tokens.get(telegram_user_id)
        if data:
            expires_at = data.get("expires_at")
            if not isinstance(expires_at, datetime):
                return data["access_token"]  # срок неизвестен: решает агент
            if expires_at.tzinfo is not None:
                expires_at = expires_at.replace(tzinfo=None)
            if expires_at > datetime.utcnow() + timedelta(seconds=ACCESS_TOKEN_MIN_LIFETIME_S):
                return data["access_token"]
        if await asyncio.shield(self._refresh_single_token(telegram_user_id)):
            return self._get_access_token(telegram_user_id)
        return None

    def is_connected(self, telegram_user_id: int) -> bool:
        """Проверить, есть ли Ory tokens для пользователя."""
        return telegram_user_id in self._tokens

    def _get_access_token(self, telegram_user_id: int) -> Optional[str]:
        """Получить access_token для пользователя (None если нет)."""
        data = self._tokens.get(telegram_user_id)
        if not data:
            return None
        return data["access_token"]

    async def refresh_expiring_tokens(self, margin_seconds: int = 600):
        """Proactive refresh — обновляет токены, истекающие в ближайшие margin_seconds.

        Вызывается из scheduler каждые 10 мин. Делегирует в _refresh_single_token,
        который сериализован через per-user lock — устраняет race с reactive путём
        (WP-209 Ф5).
        """
        now = datetime.utcnow()
        refreshed = 0
        failed = 0

        # Snapshot кандидатов перед итерацией — self._tokens может меняться
        candidates: List[int] = []
        for user_id, data in list(self._tokens.items()):
            expires_at = data.get("expires_at")
            if not isinstance(expires_at, datetime):
                continue
            if expires_at.tzinfo is not None:
                expires_at = expires_at.replace(tzinfo=None)
            if expires_at > now + timedelta(seconds=margin_seconds):
                continue  # не истекает скоро
            if not data.get("refresh_token"):
                continue
            candidates.append(user_id)

        for user_id in candidates:
            ok = await self._refresh_single_token(user_id)
            if ok:
                refreshed += 1
            else:
                failed += 1
                # WP-200 follow-up: НЕ удаляем токен здесь. _refresh_single_token
                # сам делает pop+delete_ory_tokens только при InvalidGrantError.
                # На сетевые ошибки/таймауты/5xx — токен остаётся, retry на следующем
                # cycle (10 мин) или reactive path (401 → refresh). Иначе transient
                # сбой Ory мгновенно отключает пользователя без реального revoke.
                logger.warning(
                    f"Gateway: proactive refresh failed for user {user_id} "
                    f"(state managed by _refresh_single_token)"
                )

        if refreshed or failed:
            logger.info(f"Gateway: proactive refresh — {refreshed} ok, {failed} failed")

    async def _refresh_single_token(self, telegram_user_id: int) -> bool:
        """Refresh Ory token для одного пользователя (при 401). Возвращает True при успехе.

        Два слоя сериализации:
          - in-memory `_refresh_locks[user_id]` — concurrent корутины внутри **одного** процесса.
          - БД `SELECT ... FOR UPDATE` через `refresh_ory_token_with_lock` — concurrent **процессы**
            (бот в Railway + iwe-gateway-bridge.py локально). WP-200 follow-up — устраняет
            multi-writer race на rotating refresh_token Ory.

        Layered порядок: asyncio.Lock → asyncpg transaction → FOR UPDATE.
        Deadlock невозможен — порядок захвата детерминирован (per-user).
        """
        lock = self._refresh_locks.setdefault(telegram_user_id, asyncio.Lock())
        async with lock:
            data = self._tokens.get(telegram_user_id)
            if not data:
                # Cache miss — закрывает silent Путь A (peer-session 2026-06-01-19,
                # Block GTW): 6+ user_id за 7 дней получали `refresh failed (not
                # disconnecting)` без предшествующих refresh-логов = единственный
                # путь возврата False БЕЗ логирования. Подгипотезы A1 (OAuth не
                # завершился), A2 (restart wiped memory + load_tokens_from_db
                # пропустил), A3 (save silently failed), A4 multi-worker — все
                # закрываются единым defensive reload из БД + явный лог.
                logger.warning(
                    f"Gateway: token cache miss for user {telegram_user_id} — "
                    f"attempting DB reload"
                )
                # WP-7 GTW6: this warning alone never reaches any sink Grafana can
                # query (error_logs captures ERROR+ only) — record a metric row so
                # cache-miss spikes are actually observable/alertable.
                asyncio.ensure_future(self._record_token_cache_miss_metric())
                from db.queries.ory_tokens import load_one_ory_token
                row = await load_one_ory_token(telegram_user_id)
                if row is None:
                    logger.warning(
                        f"Gateway: no token for user {telegram_user_id} in cache or DB "
                        f"— treating as not connected (re-auth needed)"
                    )
                    return False
                # Repopulate in-memory cache и идём в нормальный refresh-путь —
                # `refresh_ory_token_with_lock` сделает double-check expires_at
                # и вернёт cached или запросит Ory.
                expires_at = row["expires_at"]
                if isinstance(expires_at, datetime) and expires_at.tzinfo is not None:
                    expires_at = expires_at.replace(tzinfo=None)
                self._tokens[telegram_user_id] = {
                    "access_token": row["access_token"],
                    "refresh_token": row["refresh_token"],
                    "expires_at": expires_at,
                    "ory_id": row.get("ory_id"),
                }
                logger.info(
                    f"Gateway: token reloaded from DB for user {telegram_user_id}"
                )
                data = self._tokens[telegram_user_id]

            # NB: In-memory double-check НЕ делаем — _tokens может быть несвежим
            # относительно БД (bridge мог обновить под FOR UPDATE'ом). Пусть
            # refresh_ory_token_with_lock сам сделает double-check под БД-lock'ом —
            # round-trip ~10ms против риска вернуть stale access_token.
            expires_at = data.get("expires_at")
            if isinstance(expires_at, datetime) and expires_at.tzinfo is not None:
                expires_at = expires_at.replace(tzinfo=None)

            try:
                from clients.ory_oauth import ory_oauth, InvalidGrantError
                from db.queries.ory_tokens import refresh_ory_token_with_lock, delete_ory_tokens

                # БД-сериализация: refresh выполняется под row-lock.
                # Если другой процесс (bridge) уже сделал refresh → double-check внутри
                # `refresh_ory_token_with_lock` вернёт свежий токен из БД без вызова Ory.
                result = await refresh_ory_token_with_lock(
                    chat_id=telegram_user_id,
                    refresh_fn=ory_oauth.refresh_access_token,
                    fresh_threshold_seconds=60,
                )
                if result is None:
                    logger.warning(
                        f"Gateway: refresh returned None for user {telegram_user_id} "
                        f"(ory_id={(data.get('ory_id') or '?')[:8]}..., "
                        f"token_age={(datetime.utcnow() - expires_at).seconds // 60 if isinstance(expires_at, datetime) else '?'}min expired)"
                    )
                    return False

                # Sync in-memory cache с тем, что в БД (могло измениться bridge'ем).
                self._tokens[telegram_user_id] = {
                    "access_token": result["access_token"],
                    "refresh_token": result["refresh_token"],
                    "expires_at": result["expires_at"],
                    "ory_id": result["ory_id"] or data.get("ory_id"),
                }
                if result.get("from_cache"):
                    logger.info(
                        f"Gateway: token for user {telegram_user_id} already fresh in DB "
                        f"(updated by another writer, e.g. bridge)"
                    )
                else:
                    logger.info(f"Gateway: refreshed token for user {telegram_user_id}")
                return True
            except InvalidGrantError:
                # Refresh token отозван (Ory вернул invalid_grant) — транзакция в
                # refresh_ory_token_with_lock уже откатилась (raise внутри async with
                # transaction = rollback). Чистим in-memory и БД отдельно.
                self._tokens.pop(telegram_user_id, None)
                try:
                    await delete_ory_tokens(telegram_user_id)
                except Exception:
                    pass
                logger.warning(f"Gateway: invalid_grant for user {telegram_user_id} — token cleared, re-auth required")
                return False
            except Exception as e:
                logger.error(f"Gateway: refresh error for user {telegram_user_id}: {e}", exc_info=True)
                return False
        # NB: _refresh_locks НЕ удаляется при invalid_grant — lock остаётся в setdefault-словаре
        # до restart процесса. Это benign: при re-auth user_id получит свежий setdefault.
        # Удалять lock под `async with lock` самим owner'ом — race с параллельной setdefault.

    async def _record_token_cache_miss_metric(self) -> None:
        """Fire-and-forget write to health.internal_metrics (WP-7 GTW6).

        Best-effort: a failure here must not affect the OAuth refresh path, so
        errors are logged and swallowed (same shape as _delete_ory_tokens_from_db).
        """
        try:
            from db.queries.internal_metrics import record_internal_metric
            await record_internal_metric("gateway_token_cache_miss", "aist-bot", 1.0)
        except Exception as e:
            logger.error(f"Gateway: failed to record token_cache_miss metric: {e}")

    # =========================================================================
    # CIRCUIT BREAKER
    # =========================================================================

    def _is_circuit_open(self) -> bool:
        if not self._circuit_open:
            return False
        if time.time() - self._last_failure > self.RECOVERY_TIME:
            logger.info("Gateway: circuit breaker half-open, trying recovery")
            return False
        return True

    def _record_failure(self):
        self._failures += 1
        self._last_failure = time.time()
        if self._failures >= self.FAILURE_THRESHOLD:
            self._circuit_open = True
            logger.warning("Gateway: circuit breaker OPEN")

    def _record_success(self):
        if self._failures > 0 or self._circuit_open:
            logger.info("Gateway: circuit breaker CLOSED")
        self._failures = 0
        self._circuit_open = False

    # =========================================================================
    # JSON-RPC CALLS
    # =========================================================================

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    # WP-392 Ф3.1: hermes_chat — прокси к Hermes-рантайму (DP.SC.167, T4)
    HERMES_TIMEOUT_MESSAGE = (
        "Запрос обрабатывался слишком долго (лимит 25 секунд). "
        "Попробуй упростить вопрос или разбить на части."
    )
    # WP-392: hermes_chat требует отдельного таймаута — Railway Hermes может работать до 60с
    # (ASCII-арт, HTML, диаграммы). Глобальный GATEWAY_MCP_TIMEOUT=35 — временная заглушка
    # в Railway env; здесь — постоянный per-tool override.
    HERMES_CALL_TIMEOUT = int(os.getenv("GATEWAY_MCP_HERMES_TIMEOUT", "60"))

    async def hermes_chat(
        self,
        message: str,
        telegram_user_id: int,
        session_id: Optional[str] = None,
    ) -> Optional[str]:
        """Вызов hermes_chat через gateway-mcp.

        Возвращает текст ответа (или информативное сообщение о таймауте — его
        показываем пользователю), либо None если рантайм недоступен. На None
        вызывающий сам решает, что показать: переподключение (нет токена) или
        нейтральное «попробуй позже». Имя рантайма наружу не утекает (РП7
        BOT-HERMES1).
        """
        args: dict = {"message": message}
        if session_id:
            args["session_id"] = session_id
        result = await self._call(
            "hermes_chat", args,
            telegram_user_id=telegram_user_id,
            timeout=self.HERMES_CALL_TIMEOUT,
        )
        if result is None:
            return None
        # Gateway возвращает { content: [{ type: "text", text: "..." }], isError?: bool }
        content = result.get("content", [])
        raw_text = content[0].get("text", "") if content else ""
        # Парсим JSON-ответ gateway (timeout / error / нормальный)
        try:
            import json
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                if parsed.get("error") == "timeout":
                    return parsed.get("message", self.HERMES_TIMEOUT_MESSAGE)
                if parsed.get("error"):
                    return None
                if "response" in parsed:
                    return str(parsed["response"])
        except (ValueError, TypeError):
            pass
        return raw_text or None

    async def _call(self, tool_name: str, arguments: dict,
                    telegram_user_id: Optional[int] = None,
                    timeout: Optional[int] = None,
                    best_effort: bool = False,
                    bearer: Optional[str] = None) -> Optional[dict]:
        """Вызов инструмента Gateway MCP через JSON-RPC.

        Args:
            tool_name: имя инструмента (с prefix, напр. 'knowledge_search')
            arguments: аргументы вызова
            telegram_user_id: ID пользователя для Bearer token
            best_effort: optional read with its own fallback (WP-417 Ф7): no retry after a
                timeout or HTTP error, and its failures do not count towards the shared
                circuit breaker, so one slow optional read cannot switch off every tool.
            bearer: explicit token instead of the user's Ory token; the user's token is not
                looked up. No caller passes it since WP-578 F29 variant G (06.12).

        Returns:
            Результат вызова или None при ошибке
        """
        _last_call_error.set("ok")

        if self._is_circuit_open():
            logger.debug("Gateway: circuit breaker open, skipping")
            _last_call_error.set("circuit_open")
            return None

        # WP-209 Ф4: сериализуем запросы к Gateway через global semaphore.
        # Защита от Cloudflare 429 (burst от scheduler pre-gen fan-out).
        async with self._call_semaphore:
            return await self._do_call(tool_name, arguments, telegram_user_id, timeout=timeout,
                                       best_effort=best_effort, bearer=bearer)

    async def _do_call(self, tool_name: str, arguments: dict,
                       telegram_user_id: Optional[int] = None,
                       timeout: Optional[int] = None,
                       best_effort: bool = False,
                       bearer: Optional[str] = None) -> Optional[dict]:
        """Фактический HTTP call. Вызывается только из _call под semaphore."""

        def record_failure() -> None:
            if not best_effort:
                self._record_failure()

        payload = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments
            },
            "id": self._next_id()
        }

        # Auth header
        headers: Dict[str, str] = {}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        elif telegram_user_id:
            token = self._get_access_token(telegram_user_id)
            if not token:
                # In-memory cache miss (restart / race with OAuth callback) не
                # значит «токена нет» — _refresh_single_token() уже умеет
                # подгружать его из БД (WP-200), но раньше эта подгрузка
                # срабатывала только реактивно, после 401. Без неё запрос
                # с валидным токеном в БД отбивался здесь мгновенно и молча
                # (инцидент 2026-07-22 20:53 UTC: grant_consent → None x4).
                #
                # Негативный кэш: T0/непривязанные пользователи структурно не
                # имеют токена в БД — без TTL-паузы каждый их вызов долбит
                # load_one_ory_token() и спамит cache-miss метрику (см.
                # NO_TOKEN_CACHE_TTL выше).
                no_token_since = self._no_token_users.get(telegram_user_id)
                within_negative_ttl = (
                    no_token_since is not None
                    and time.time() - no_token_since < self.NO_TOKEN_CACHE_TTL
                )
                if within_negative_ttl:
                    token = None
                else:
                    # Таймстамп трогаем ТОЛЬКО когда реально сходили в _refresh_single_token —
                    # иначе непрерывный трафик от одного user'а (интервал < TTL) на каждом вызове
                    # переписывает no_token_since вперёд → окно подавления никогда не истекает
                    # (найдено независимой code-review проверкой, 2026-07-23).
                    # shield: a caller's wait_for must not cut a refresh between Ory rotating
                    # the refresh token and the database storing it (WP-417 Ф7 review)
                    if await asyncio.shield(self._refresh_single_token(telegram_user_id)):
                        token = self._get_access_token(telegram_user_id)
                    if token:
                        self._no_token_users.pop(telegram_user_id, None)
                    else:
                        self._no_token_users[telegram_user_id] = time.time()
            if token:
                headers["Authorization"] = f"Bearer {token}"
            else:
                # Требуется пользовательский контекст, но токенов нет.
                # Не делаем запрос без авторизации — gateway отобьёт 401 ещё до
                # маршрутизации, а refresh нечего рефрешить.
                _last_call_error.set("not_authorized")
                logger.warning(
                    f"Gateway: call to '{tool_name}' for user {telegram_user_id} "
                    f"skipped — no Ory token (re-auth needed)"
                )
                return None

        # Trace correlation
        try:
            from core.tracing import get_current_trace
            trace = get_current_trace()
            if trace:
                headers["x-trace-id"] = trace.trace_id
        except ImportError:
            pass

        # Arguments of personal settings and notes are not written even at DEBUG.
        shown = "<redacted>" if tool_name in _REDACTED_ARGUMENT_TOOLS else arguments
        logger.debug(f"Gateway: {tool_name}({shown}), user={telegram_user_id}")

        session = await self._get_session()
        last_error = None

        for attempt in range(self.MAX_RETRIES + 1):
            timeout = (timeout or self.DEFAULT_TIMEOUT) if attempt == 0 else (timeout or self.RETRY_TIMEOUT)

            try:
                async with session.post(
                    self.url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout)
                ) as resp:
                    if resp.status == 401 and telegram_user_id and attempt == 0 and not bearer:
                        # Token expired — try refresh
                        logger.info(f"Gateway: 401 for user {telegram_user_id}, attempting refresh")
                        refreshed = await asyncio.shield(self._refresh_single_token(telegram_user_id))
                        if refreshed:
                            # Update header and retry
                            new_token = self._get_access_token(telegram_user_id)
                            if new_token:
                                headers["Authorization"] = f"Bearer {new_token}"
                            continue
                        else:
                            # WP-209 Ф5: не disconnect() в reactive пути. Raced
                            # thundering herd мог успешно обновить токен в другой
                            # корутине — disconnect всё сносит. Помечаем как
                            # token_expired, UX показывает кнопку переподключения.
                            # Окончательный disconnect — только в proactive cron
                            # после явного invalid_grant от Ory.
                            logger.warning(f"Gateway: refresh failed for user {telegram_user_id} (not disconnecting)")
                            _last_call_error.set("token_expired")
                            return None
                    elif resp.status == 401:
                        logger.warning(f"Gateway: 401 for user {telegram_user_id} after retry")
                        _last_call_error.set("token_expired")
                        return None
                    if resp.status == 403:
                        logger.warning(f"Gateway: 403 for user {telegram_user_id} — no subscription")
                        _last_call_error.set("no_subscription")
                        return None
                    if resp.status == 429 and attempt == 0:
                        # WP-209 Ф4: Cloudflare rate limit. Парсим Retry-After,
                        # ждём, повторяем (max 1 попытка). Источник бёрстов —
                        # scheduler-jobs (pre-gen, digest fan-out) из-за WP-212
                        # B4.13 (все knowledge-запросы через Gateway).
                        retry_after_raw = resp.headers.get("Retry-After", "1")
                        try:
                            retry_after = min(float(retry_after_raw), 5.0)
                        except (ValueError, TypeError):
                            retry_after = 1.0
                        logger.warning(
                            f"Gateway: 429 rate limited, Retry-After={retry_after_raw} "
                            f"→ sleeping {retry_after:.1f}s (user={telegram_user_id})"
                        )
                        self._rate_limited_total += 1
                        await asyncio.sleep(retry_after)
                        continue
                    elif resp.status == 429:
                        logger.warning(f"Gateway: 429 after retry (user={telegram_user_id})")
                        _last_call_error.set("rate_limited")
                        record_failure()
                        return None
                    if resp.status == 200:
                        data = await resp.json()
                        if "result" in data:
                            # best_effort reads neither open nor close the shared breaker:
                            # frequent cheap successes must not hide failures of other tools
                            if not best_effort:
                                self._record_success()
                            return data["result"]
                        if "error" in data:
                            error_msg = data["error"].get("message", str(data["error"]))
                            if tool_name in _REDACTED_ARGUMENT_TOOLS:  # may echo arguments
                                error_msg = f"<redacted>, code={data['error'].get('code')}"
                            logger.error(f"Gateway JSON-RPC error: {error_msg}")
                            _last_call_error.set("rpc_error")
                            return None
                        logger.warning(f"Gateway: unexpected response: {list(data.keys())}")
                        _last_call_error.set("rpc_error")
                        return None
                    else:
                        error = await resp.text()
                        if tool_name in _REDACTED_ARGUMENT_TOOLS:  # may echo arguments
                            error = "<redacted>"
                        logger.error(f"Gateway HTTP {resp.status}: {error[:200]}")
                        last_error = f"HTTP {resp.status}"
                        _last_call_error.set("http_error")
                        record_failure()
                        if best_effort:
                            break
            except asyncio.TimeoutError:
                last_error = "timeout"
                _last_call_error.set("timeout")
                if attempt < self.MAX_RETRIES and not best_effort:
                    logger.warning(f"Gateway timeout ({timeout}s), retry {attempt + 1}")
                    await asyncio.sleep(1)
                    continue
                record_failure()
                if best_effort:
                    break
            except Exception as e:
                logger.error(f"Gateway exception: {e}")
                _last_call_error.set("http_error")
                record_failure()
                return None

        logger.warning("Gateway: unavailable, continuing without MCP")
        return None

    def _parse_text_content(self, result: Optional[dict]) -> Any:
        """Извлекает текстовый контент из MCP result.

        Корректный MCP spec: если tool вернул ошибку execution, result имеет
        isError=true. Gateway проксирует backend-ошибки именно так, content
        содержит "Backend error: ..." как текстовое описание. Клиент обязан
        читать isError и не трактовать text как успех.
        """
        if not result or "content" not in result:
            return None
        # MCP spec: tool execution error indicator
        if result.get("isError"):
            error_text = ""
            for item in result.get("content", []):
                if item.get("type") == "text":
                    error_text = item.get("text", "")
                    break
            logger.warning(f"Gateway: MCP tool isError=true, content={error_text[:200]}")
            _last_call_error.set("rpc_error")
            return None
        for item in result.get("content", []):
            if item.get("type") == "text":
                text = item.get("text", "null")
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return None

    # =========================================================================
    # UNIFIED SEARCH (fan-out по всем бэкендам)
    # =========================================================================

    async def search(self, query: str, telegram_user_id: Optional[int] = None,
                     limit: int = 5) -> List[dict]:
        """Unified search через Gateway (L2 + L4 + BYOB).

        Gateway делает fan-out ко всем бэкендам, дедуплицирует, сортирует по score.
        """
        result = await self._call("search", {"query": query, "limit": limit}, telegram_user_id)
        data = self._parse_text_content(result)
        if isinstance(data, list):
            return data
        return []

    # =========================================================================
    # KNOWLEDGE MCP (prefix: knowledge_)
    # =========================================================================

    async def knowledge_search(self, query: str, limit: int = 5,
                               source_type: Optional[str] = None,
                               telegram_user_id: Optional[int] = None) -> List[dict]:
        """Поиск по знаниям (L2: Pack, guides, DS).

        B4.20: при token_expired — fallback на анонимный запрос (без Bearer).
        knowledge-mcp (L2) возвращает платформенные документы (user_id IS NULL)
        без аутентификации. Личные документы (L4) не возвращаются — это ожидаемо.
        """
        args: Dict[str, Any] = {"query": query, "limit": limit}
        if source_type:
            args["source_type"] = source_type

        result = await self._call("knowledge_search", args, telegram_user_id)
        data = self._parse_text_content(result)
        if isinstance(data, list):
            return data

        # B4.20: fallback — токен истёк или refresh не прошёл, но L2 публичный
        if _last_call_error.get() == "token_expired" and telegram_user_id:
            logger.info(f"Gateway: knowledge_search fallback (no auth) for user {telegram_user_id}")
            result = await self._call("knowledge_search", args, telegram_user_id=None)
            data = self._parse_text_content(result)
            if isinstance(data, list):
                return data

        return []

    async def knowledge_get_document(self, filename: str,
                                     source: Optional[str] = None,
                                     telegram_user_id: Optional[int] = None) -> Optional[dict]:
        """Получить документ по имени файла."""
        args: Dict[str, Any] = {"filename": filename}
        if source:
            args["source"] = source
        result = await self._call("knowledge_get_document", args, telegram_user_id)
        return self._parse_text_content(result)

    async def knowledge_list_sources(self, source_type: Optional[str] = None,
                                     telegram_user_id: Optional[int] = None) -> List[dict]:
        """Список доступных баз знаний."""
        args: Dict[str, Any] = {}
        if source_type:
            args["source_type"] = source_type
        result = await self._call("knowledge_list_sources", args, telegram_user_id)
        data = self._parse_text_content(result)
        if isinstance(data, list):
            return data
        return []

    # =========================================================================
    # DIGITAL TWIN MCP (prefix: dt_)
    # =========================================================================

    async def dt_read(self, path: str, telegram_user_id: int) -> Optional[Any]:
        """Читать данные ЦД пользователя через Gateway."""
        result = await self._call("dt_read_digital_twin", {"path": path}, telegram_user_id)
        return self._parse_text_content(result)

    async def dt_write(self, path: str, data: Any, telegram_user_id: int) -> Optional[dict]:
        """Записать данные в ЦД через Gateway."""
        result = await self._call("dt_write_digital_twin", {"path": path, "data": data}, telegram_user_id)
        return self._parse_text_content(result)

    async def dt_read_activity(
        self, telegram_user_id: int, date_from: Optional[str] = None, date_to: Optional[str] = None
    ) -> Optional[dict]:
        """Дни активности по местам (IWE, клуб, LMS, бот) из журнала событий платформы.

        Moscow dates, inclusive; the server defaults to the last 28 days. Returns
        {"days": [{"day", "channel", "events"}], "period", "as_of", "source"} or None
        (no subscription, circuit open, server error), so callers fall back to bot-only data.
        """
        args: dict = {}
        if date_from:
            args["from"] = date_from
        if date_to:
            args["to"] = date_to
        result = await self._call("dt_read_activity", args, telegram_user_id, timeout=5, best_effort=True)
        parsed = self._parse_text_content(result)
        return parsed if isinstance(parsed, dict) and isinstance(parsed.get("days"), list) else None

    async def dt_read_activity_totals(self, telegram_user_id: int) -> Optional[dict]:
        """All-time active days, streak and record per place (3_derived.3_15_activity).

        Written nightly by the Profiler from learning.activity_summary (WP-417 Ф7). Returns
        {"channels": {place: {...}}, "as_of", "source"} or None (not computed yet, no
        subscription, gateway down), so callers keep the bot's own counters.
        """
        result = await self._call("dt_read_digital_twin", {"path": "3_derived.3_15_activity"},
                                  telegram_user_id, timeout=5, best_effort=True)
        parsed = self._parse_text_content(result)
        return parsed if isinstance(parsed, dict) and isinstance(parsed.get("channels"), dict) else None

    async def dt_read_degree(self, telegram_user_id: int) -> Optional[dict]:
        """Current qualification: {level, numeric, ...} or None.

        Reads 3_derived.3_8_degree (the Profiler recomputes it nightly) and, while that is empty
        (new qualification before the night run, profile not computed yet), the source it is
        computed from, 2_collected.2_2_courses.qualification_level written by dt_sync from LMS.
        Same fallback as handlers/twin.py and states/utilities/mydata.py.
        """
        first_error = "ok"
        for path in ("3_derived.3_8_degree", "2_collected.2_2_courses.qualification_level"):
            result = await self._call("dt_read_digital_twin", {"path": path},
                                      telegram_user_id, timeout=5, best_effort=True)
            parsed = self._parse_text_content(result)
            if isinstance(parsed, dict) and isinstance(parsed.get("level"), str) and parsed["level"]:
                return parsed
            if first_error == "ok":
                first_error = _last_call_error.get()
        # Each _call resets the code; a failed primary read must not hide behind an empty
        # fallback read, or "no qualification" and "could not read it" look the same (WP-417 Ф8).
        if first_error != "ok":
            _last_call_error.set(first_error)
        return None

    async def dt_describe(self, path: str, telegram_user_id: Optional[int] = None) -> Optional[str]:
        """Описание метамодели ЦД."""
        result = await self._call("dt_describe_by_path", {"path": path}, telegram_user_id)
        return self._parse_text_content(result)

    # =========================================================================
    # PERSONAL KNOWLEDGE MCP (prefix: personal_)
    # =========================================================================

    async def personal_search(self, query: str, telegram_user_id: int,
                              limit: int = 5) -> List[dict]:
        """Поиск по личным знаниям пользователя (L4)."""
        result = await self._call(
            "personal_search", {"query": query, "limit": limit}, telegram_user_id
        )
        data = self._parse_text_content(result)
        if isinstance(data, list):
            return data
        return []

    async def personal_wp_list(self, telegram_user_id: int, timeout: int = 5) -> tuple:
        """Active rows of the person's live WP registry (personal_wp_list, WP-262 wave 0).

        The platform finds the governance repository and parses docs/WP-REGISTRY.md with the
        person's own pass; the bot never reads GitHub for it. Returns (outcome, rows):
        - WP_LIST_OK: rows = list of {wp, status, priority, title, progress?} (may be empty);
        - WP_LIST_NO_ACCESS: no valid platform access (not signed in, pass expired, no
          subscription or too low a tier) or the service refused the pass;
        - WP_LIST_NOT_FOUND: signed in, but no connected source holds the registry;
        - WP_LIST_AMBIGUOUS: the registry is in more than one connected source;
        - WP_LIST_UNAVAILABLE: gateway down, timeout or an unexpected answer.
        """
        result = await self._call(
            "personal_wp_list", {}, telegram_user_id, timeout=timeout, best_effort=True
        )
        if result is None:
            code = _last_call_error.get()
            return (WP_LIST_NO_ACCESS if code in _NO_PASS_ERRORS else WP_LIST_UNAVAILABLE), []
        if result.get("isError"):
            return _wp_list_error_outcome(result), []
        parsed = self._parse_text_content(result)
        rows = parsed.get("rows") if isinstance(parsed, dict) else None
        if not isinstance(rows, list):
            logger.warning("Gateway: personal_wp_list returned no rows list")
            return WP_LIST_UNAVAILABLE, []
        return WP_LIST_OK, [row for row in rows if isinstance(row, dict)]

    async def _personal_plan(self, tool_name: str, arguments: dict, telegram_user_id: int,
                             timeout: int) -> tuple:
        """(outcome, payload) of a live plan read through the platform (WP-262 F4)."""
        result = await self._call(tool_name, arguments, telegram_user_id, timeout=timeout, best_effort=True)
        if result is None:
            code = _last_call_error.get()
            if code == "no_subscription":
                return PLAN_NO_SUBSCRIPTION, {}
            return (PLAN_NO_SIGNIN if code in _NO_PASS_ERRORS else PLAN_UNAVAILABLE), {}
        if result.get("isError"):
            return _plan_error_outcome(tool_name, result)
        parsed = self._parse_text_content(result)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("content"), str):
            logger.warning(f"Gateway: {tool_name} returned no content")
            return PLAN_UNAVAILABLE, {}
        return PLAN_OK, parsed

    async def personal_day_plan(self, telegram_user_id: int, date: Optional[str] = None,
                                timeout: int = 10) -> tuple:
        """The person's day plan read live by the platform (gateway tool personal_day_plan):
        the plan of `date` (YYYY-MM-DD, the person's own day), or the latest one without it.
        The platform finds the governance repository and knows where plans live (current/ or
        the archive once the day is closed); the bot never reads GitHub for it.
        Returns (PLAN_*, payload); payload of PLAN_OK has content, date, day_closed, today_utc."""
        arguments = {"date": date} if date else {}
        return await self._personal_plan("personal_day_plan", arguments, telegram_user_id, timeout)

    async def personal_week_plan(self, telegram_user_id: int, kind: str = "plan",
                                 timeout: int = 10) -> tuple:
        """The person's latest week plan (kind="plan") or week report (kind="report") read
        live by the platform (gateway tool personal_week_plan, knowledge-mcp week_plan).
        Returns (PLAN_*, payload); payload of PLAN_OK has content, week, week_start, archived."""
        return await self._personal_plan("personal_week_plan", {"kind": kind}, telegram_user_id, timeout)

    async def person_time_zone(self, telegram_user_id: int) -> tuple:
        """The person's own IANA zone from the platform profile (gateway tool person_time_zone,
        WP-262 F12). Returns (TIME_ZONE_SET, name), (TIME_ZONE_UNSET, None),
        (TIME_ZONE_NO_ACCESS, None) or (TIME_ZONE_UNAVAILABLE, None)."""
        result = await self._call("person_time_zone", {}, telegram_user_id, timeout=5, best_effort=True)
        if result is None:
            code = _last_call_error.get()
            return (TIME_ZONE_NO_ACCESS if code in _NO_PASS_ERRORS else TIME_ZONE_UNAVAILABLE), None
        if result.get("isError"):
            refusal = _time_zone_refusal(result)
            return (TIME_ZONE_NO_ACCESS if refusal == TIME_ZONE_NO_ACCESS else TIME_ZONE_UNAVAILABLE), None
        parsed = self._parse_text_content(result)
        if not isinstance(parsed, dict) or "time_zone" not in parsed:
            logger.warning("Gateway: person_time_zone gave no zone field")
            return TIME_ZONE_UNAVAILABLE, None
        name = parsed["time_zone"]
        if isinstance(name, str) and name:
            return TIME_ZONE_SET, name
        if parsed.get("invalid_stored") is True:
            return TIME_ZONE_INVALID_STORED, None
        return TIME_ZONE_UNSET, None

    async def recommendation_context(self, telegram_user_id: int, timeout: float = 4) -> tuple:
        """Read-only view of the person's last method selection (gateway tool
        recommendation_context, tool_version 1, WP-521): the person's ISO week, the last
        issued method or refusal and why it was chosen. Input is empty (identity comes from
        the token). Never issues or writes anything. Returns (RC_OK, payload dict),
        (RC_NO_ACCESS, {}) or (RC_UNAVAILABLE, {}); callers treat the last two as "no context"."""
        result = await self._call(
            "recommendation_context", {}, telegram_user_id, timeout=timeout, best_effort=True
        )
        if result is None:
            code = _last_call_error.get()
            return (RC_NO_ACCESS if code in _NO_PASS_ERRORS else RC_UNAVAILABLE), {}
        if result.get("isError"):
            return _recommendation_context_refusal(result), {}
        parsed = self._parse_text_content(result)
        if not isinstance(parsed, dict) or "history_state" not in parsed:
            logger.warning("Gateway: recommendation_context gave no history_state")
            return RC_UNAVAILABLE, {}
        return RC_OK, parsed

    async def set_person_time_zone(self, telegram_user_id: int, name: str) -> str:
        """Pass the person's choice to the platform, which validates and stores it (gateway tool
        set_person_time_zone). Returns TIME_ZONE_SAVED, TIME_ZONE_INVALID, TIME_ZONE_NO_ACCESS
        or TIME_ZONE_UNAVAILABLE."""
        result = await self._call("set_person_time_zone", {"time_zone": name}, telegram_user_id, timeout=5)
        if result is None:
            code = _last_call_error.get()
            return TIME_ZONE_NO_ACCESS if code in _NO_PASS_ERRORS else TIME_ZONE_UNAVAILABLE
        if result.get("isError"):
            return _time_zone_refusal(result)
        parsed = self._parse_text_content(result)
        if isinstance(parsed, dict) and parsed.get("saved") is True:
            return TIME_ZONE_SAVED
        logger.warning("Gateway: set_person_time_zone gave no confirmation")
        return TIME_ZONE_UNAVAILABLE

    async def _notifications(self, tool_name: str, arguments: dict, telegram_user_id: int,
                             best_effort: bool = False) -> tuple:
        """(outcome, answer) of a Notification Center tool called as the person."""
        result = await self._call(tool_name, arguments, telegram_user_id, timeout=5, best_effort=best_effort)
        if result is None:
            code = _last_call_error.get()
            return (NOTIFICATIONS_NO_ACCESS if code in _NO_PASS_ERRORS else NOTIFICATIONS_UNAVAILABLE), {}
        if result.get("isError"):
            error, no_access = _refusal_code(result)
            if no_access:
                return NOTIFICATIONS_NO_ACCESS, {}
            logger.warning("Gateway: %s refused: %s", tool_name, error)
            return NOTIFICATIONS_UNAVAILABLE, {}
        parsed = self._parse_text_content(result)
        return (NOTIFICATIONS_OK, parsed) if isinstance(parsed, dict) else (NOTIFICATIONS_UNAVAILABLE, {})

    async def notification_catalog(self, telegram_user_id: int) -> tuple:
        """The person's notification kinds with their switches (gateway tool
        notifications_catalog_read). Returns (NOTIFICATIONS_OK, list of kinds),
        (NOTIFICATIONS_NO_ACCESS, []) or (NOTIFICATIONS_UNAVAILABLE, [])."""
        outcome, answer = await self._notifications(
            "notifications_catalog_read", {}, telegram_user_id, best_effort=True
        )
        if outcome != NOTIFICATIONS_OK:
            return outcome, []
        catalog = answer.get("catalog")
        if not isinstance(catalog, list):
            logger.warning("Gateway: notifications_catalog_read gave no catalog")
            return NOTIFICATIONS_UNAVAILABLE, []
        return NOTIFICATIONS_OK, catalog

    async def set_notification_enabled(self, telegram_user_id: int, kind: str, enabled: bool) -> str:
        """Pass the person's switch to the Notification Center, which owns it (gateway tool
        notifications_catalog_update). NOTIFICATIONS_OK only when the center confirms the new state."""
        outcome, answer = await self._notifications(
            "notifications_catalog_update", {"kind": kind, "enabled": enabled}, telegram_user_id
        )
        if outcome != NOTIFICATIONS_OK:
            return outcome
        entry = answer.get("entry")
        if isinstance(entry, dict) and entry.get("enabled") is enabled:
            return NOTIFICATIONS_OK
        logger.warning("Gateway: notifications_catalog_update gave no confirmation")
        return NOTIFICATIONS_UNAVAILABLE

    async def note_tool(self, tool_name: str, arguments: dict, telegram_user_id: int,
                        timeout: float) -> tuple:
        """One call of a platform note tool (WP-262 F4). Returns (transport, answer):
        "ok" - the tool answered, answer is its JSON; "no_pass" - no usable sign-in;
        "no_subscription"; "refused" - rejected before any write; "unavailable" - not sent;
        "unknown" - possibly sent, the answer is lost. Repeating is the caller's decision."""
        result = await self._call(tool_name, arguments, telegram_user_id,
                                  timeout=timeout, best_effort=True)
        if result is not None:
            return _note_answer(result)
        code = _last_call_error.get()
        if code == "no_subscription":
            return "no_subscription", {}
        if code in _NO_PASS_ERRORS:
            return "no_pass", {}
        if code in ("circuit_open", "rate_limited"):
            return "unavailable", {}
        return "unknown", {}

    def known_ory_id(self, telegram_user_id: int) -> Optional[str]:
        """Ory identity of the token already in memory; never touches the network or the DB."""
        return (self._tokens.get(telegram_user_id) or {}).get("ory_id")

    async def personal_write(self, source: str, path: str, content: str,
                             message: str, telegram_user_id: int) -> Optional[dict]:
        """Запись в личный репозиторий пользователя (L4)."""
        result = await self._call(
            "personal_write",
            {"source": source, "path": path, "content": content, "message": message},
            telegram_user_id,
        )
        return self._parse_text_content(result)

    async def capture_trace(self, sensor_id: str, event_type: str, content: dict,
                            telegram_user_id: int,
                            external_id: Optional[str] = None) -> Optional[dict]:
        """Record a user trace via the gateway -> trace-accountant (WP-427, DP.SC.182).

        Additive-consent sensors (bot_note, bot_reflection) write straight to domain_event.
        The user is identified by the per-user Ory token the gateway forwards (the backend
        reads `sub` from the gateway assertion), so no user_id is sent from here.
        external_id lets retries of the same note dedup on the backend (ON CONFLICT).
        """
        args = {"sensor_id": sensor_id, "event_type": event_type, "content": content}
        if external_id:
            args["external_id"] = external_id
        return await self._call("capture_trace", args, telegram_user_id)

    # =========================================================================
    # GATEWAY-LEVEL TOOLS
    # =========================================================================

    async def get_instructions(
        self,
        telegram_user_id: Optional[int] = None,
        level: Optional[str] = None,
        best_effort: bool = False,
    ) -> Optional[str]:
        """Получить IWE system instructions через Gateway (level: None = full)."""
        arguments = {"level": level} if level else {}
        result = await self._call("get_instructions", arguments, telegram_user_id, best_effort=best_effort)
        return self._parse_text_content(result)

    # =========================================================================
    # WP-349 Ф30: ONBOARDING PROJECTION TOOLS
    # =========================================================================

    async def get_journey_state(self, telegram_user_id: int) -> Optional[dict]:
        """Получить состояние пути оснащения пилота через Gateway.

        Returns:
            dict с ключами tech_tier, tier_source, content_stage, github_connected, has_consent
            или None при ошибке.
        """
        result = await self._call("get_journey_state", {}, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    async def get_next_onboarding_step(self, telegram_user_id: int) -> Optional[dict]:
        """Получить следующий приоритетный шаг онбординга через Gateway.

        Returns:
            dict с ключами journey_state, next_step
            или None при ошибке.
        """
        result = await self._call("get_next_onboarding_step", {}, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    async def grant_consent(
        self,
        telegram_user_id: int,
        agreed: bool = True,
        scopes: Optional[list[str]] = None,
    ) -> Optional[dict]:
        """Записать согласие на обработку данных через Gateway.

        Args:
            agreed: True — дать согласие, False — отозвать
            scopes: список scope (default: ["data_analysis", "text_analysis"])

        Returns:
            dict с ключами success, scopes_granted
            или None при ошибке.
        """
        args: dict = {"agreed": agreed}
        if scopes is not None:
            args["scopes"] = scopes
        result = await self._call("grant_consent", args, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    @property
    def last_call_error(self) -> str:
        """Error code of the latest call made by the current asyncio task (see _last_call_error)."""
        return _last_call_error.get()

    async def token_ory_id(self, telegram_user_id: int) -> Optional[str]:
        """Ory-идентичность, которой принадлежит токен пользователя; None — токена нет или ory_id не записан.

        При промахе кэша подгружает токен из БД так же, как _do_call, — чтобы проверка
        идентичности перед записью не отказывала из-за рестарта процесса.
        """
        if telegram_user_id not in self._tokens:
            await self._refresh_single_token(telegram_user_id)
        return (self._tokens.get(telegram_user_id) or {}).get("ory_id")

    async def record_cp_assessment(
        self,
        telegram_user_id: int,
        *,
        event_id: str,
        profile: dict,
        cp_scores: dict,
        questions_count: int,
        occurred_at: str,
        rcs_version: str,
        source: str = "dialogue",
        written_by: str = "tg",
    ) -> Optional[dict]:
        """Записать самооценку (РП-578 Ф21.4) через инструмент сервиса учебного контекста.

        Идемпотентно по event_id: повтор тем же ключом не создаёт вторую запись.

        Returns:
            dict {status, event_id, duplicate, event_recorded} или None при ошибке
            (причина — last_call_error; исход при timeout/http_error неизвестен).
        """
        args = {
            "event_id": event_id,
            "stage": profile["stage"],
            "cp_scores": cp_scores,
            "bottleneck_slot": profile["bottleneck_slot"],
            "recommended_stream": profile["recommended_stream"],
            "skip_to_stage": profile["skip_to_stage"],
            "questions_count": questions_count,
            "rcs_version": rcs_version,
            "source": source,
            "written_by": written_by,
            "occurred_at": occurred_at,
        }
        # Запись идёт в базу через сервис: 3 с по умолчанию не хватило после обновления токена
        # (пилот 29.10, РП-578 Ф21.4). Повтор безопасен - ключ event_id идемпотентен.
        result = await self._call(
            "learning_ctx_record_cp_assessment", args,
            telegram_user_id=telegram_user_id, timeout=self.RECORD_CP_TIMEOUT,
        )
        return self._parse_text_content(result)

    # --- Concept trainer (WP-629): thin calls of the platform's learning_ctx_trainer_* tools ---

    async def trainer_next_task(self, telegram_user_id: int, concept: Optional[str] = None) -> Optional[dict]:
        """Next task: {task, unfinished} or {task: None, reason}; None when the call failed (see last_call_error)."""
        result = await self._call("learning_ctx_trainer_next_task", {"concept": concept} if concept else {},
                                  telegram_user_id=telegram_user_id, timeout=self.TRAINER_TIMEOUT)
        return self._parse_text_content(result)

    async def trainer_submit_answer(self, telegram_user_id: int, task_id: str, edition: int, attempt_key: str,
                                    answer: Optional[dict] = None, dont_know: bool = False) -> Optional[dict]:
        """Answer one task. The same attempt_key with the same answer is a safe repeat (no second record)."""
        args: dict = {"task_id": task_id, "edition": edition, "attempt_key": attempt_key, "channel": "bot"}
        if dont_know:
            args["dont_know"] = True
        else:
            args["answer"] = answer
        result = await self._call("learning_ctx_trainer_submit_answer", args,
                                  telegram_user_id=telegram_user_id, timeout=self.TRAINER_TIMEOUT)
        return self._parse_text_content(result)

    async def trainer_my_concept_map(self, telegram_user_id: int) -> Optional[dict]:
        """The person's concept map in words: {concepts: [{concept, words, attempts}]}."""
        result = await self._call("learning_ctx_trainer_my_concept_map", {},
                                  telegram_user_id=telegram_user_id, timeout=self.TRAINER_TIMEOUT)
        return self._parse_text_content(result)

    async def get_my_stage(self, telegram_user_id: int) -> Optional[dict]:
        """The person's stage from the platform (WP-602 Ф14.1, learning-context-service get_my_stage).

        Returns {status, stage, as_of, assigned_by, missing, next_step} or None when the call
        failed or the person has no gateway token (reason — last_call_error).
        Optional read: a short timeout and best effort, so a slow platform neither delays the
        profile screen nor trips the circuit breaker for the other gateway tools.
        """
        result = await self._call("learning_ctx_get_my_stage", {}, telegram_user_id=telegram_user_id,
                                  timeout=5, best_effort=True)
        return self._parse_text_content(result)

    async def get_level_card(self, telegram_user_id: int, stage: int) -> Optional[dict]:
        """Level card of the personal development program (WP-602 Ф17, learning-context-service).

        Returns {source, card, next} — program content, nothing about the person — or None when
        the call failed or the person has no gateway token. Best effort, like get_my_stage:
        the diagnosis result is shown without the card rather than delayed.
        """
        result = await self._call("learning_ctx_get_level_card", {"stage": stage},
                                  telegram_user_id=telegram_user_id, timeout=5, best_effort=True)
        return self._parse_text_content(result)

    async def request_equipment_upgrade(
        self,
        telegram_user_id: int,
        target_tier: str,
        channel: str = "telegram",
        trigger: Optional[str] = None,
    ) -> Optional[dict]:
        """Запросить апгрейд оборудования через Gateway.

        Args:
            target_tier: "T2", "T3" или "T4"
            channel: канал запроса (telegram, web, vscode)
            trigger: что спровоцировало запрос (nudge_f, nudge_g, user_action)

        Returns:
            dict с ключами success, target_tier, current_tier, next_steps, requirements
            или None при ошибке.
        """
        args: dict = {"target_tier": target_tier, "channel": channel}
        if trigger:
            args["trigger"] = trigger
        result = await self._call("request_equipment_upgrade", args, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    async def get_onboarding_context(self, telegram_user_id: int) -> Optional[dict]:
        """Получить полный онбординг-контекст пилота через Gateway.

        Returns:
            dict с JourneyState + история шагов + активные consent + program_hint
            или None при ошибке.
        """
        result = await self._call("get_onboarding_context", {}, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    # =========================================================================
    # WP-349 Ф29: BYOK — управление пользовательскими LLM-ключами (T4)
    # =========================================================================

    async def list_llm_keys(self, telegram_user_id: int) -> Optional[list]:
        """Список BYOK LLM-ключей пользователя (маскированные)."""
        result = await self._call("list_llm_keys", {}, telegram_user_id=telegram_user_id)
        parsed = self._parse_text_content(result)
        if isinstance(parsed, dict):
            return parsed.get("keys", [])
        return None

    async def grant_llm_key(
        self,
        telegram_user_id: int,
        provider: str,
        api_key: str,
        label: Optional[str] = None,
        is_default: bool = False,
    ) -> Optional[dict]:
        """Сохранить LLM API-ключ (зашифровывается в gateway)."""
        args: dict = {"provider": provider, "api_key": api_key, "is_default": is_default}
        if label:
            args["label"] = label
        result = await self._call("grant_llm_key", args, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    async def revoke_llm_key(self, telegram_user_id: int, key_id: str) -> Optional[dict]:
        """Отозвать LLM API-ключ по UUID."""
        result = await self._call("revoke_llm_key", {"key_id": key_id}, telegram_user_id=telegram_user_id)
        return self._parse_text_content(result)

    # =========================================================================
    # BACKWARD COMPATIBILITY
    # =========================================================================

    async def read(self, path: str, telegram_user_id: int) -> Optional[Any]:
        """Alias for dt_read() — backward compatibility with digital_twin.read()."""
        return await self.dt_read(path, telegram_user_id)

    async def write(self, path: str, data: Any, telegram_user_id: int) -> Optional[dict]:
        """Alias for dt_write() — backward compatibility with digital_twin.write()."""
        return await self.dt_write(path, data, telegram_user_id)

    # =========================================================================
    # УДОБНЫЕ МЕТОДЫ ДЛЯ ЦД (миграция с digital_twin, WP-209 Ф2)
    # =========================================================================

    # Маппинг: поле бота → путь в ЦД (source-of-truth: DP.AISYS.014 § 4.5.1)
    PROFILE_DT_MAPPING = {
        'name': '1_declarative/1_1_profile/02_Имя',
        'occupation': '1_declarative/1_1_profile/01_Занятие',
        'interests': '1_declarative/1_2_goals/01_Интересы',
        'goals': '1_declarative/1_2_goals/09_Цели обучения',
        'role': '1_declarative/1_3_selfeval/06_Роли',
        'study_duration': '1_declarative/1_3_selfeval/11_Срок обучения',
        'current_problems': '1_declarative/1_4_context/01_Текущие проблемы',
        'desires': '1_declarative/1_4_context/02_Желания',
        'schedule_time': '1_declarative/1_4_context/05_Режим обучения',
        'feed_schedule_time': '1_declarative/1_4_context/04_Удобное время',
        'delivery_format': '1_declarative/1_5_delivery/01_Формат подачи',
        'detail_level': '1_declarative/1_5_delivery/02_Детализация',
    }

    async def get_user_profile(self, telegram_user_id: int) -> Optional[dict]:
        """Получить полный профиль пользователя из ЦД."""
        return await self.dt_read("", telegram_user_id)

    async def get_user_profile_ex(self, telegram_user_id: int) -> tuple:
        """Получить профиль ЦД + код ошибки.

        Returns:
            (profile_dict_or_None, reason)
            reason ∈ {"ok", "empty", "token_expired",
                      "no_subscription", "http_error", "timeout",
                      "circuit_open", "rpc_error", "not_authorized",
                      "rate_limited"}
        """
        profile = await self.dt_read("", telegram_user_id)
        reason = _last_call_error.get()
        if profile is None and reason == "ok":
            # Вызов успешен, но данных нет (пустой ЦД)
            reason = "empty"
        elif profile is not None and not isinstance(profile, dict):
            # Unexpected response shape (string, list, etc.) — dt-mcp server
            # вернул что-то кроме JSON-объекта профиля. Часто случается когда
            # ЦД пользователя ещё не инициализирован и сервер отдаёт текст
            # «profile not found» как content.type=text.
            logger.warning(
                f"Gateway: get_user_profile_ex got non-dict profile "
                f"(type={type(profile).__name__}) for user {telegram_user_id}; "
                f"preview={str(profile)[:200]!r}"
            )
            profile = None
            reason = "empty"
        elif profile is not None:
            reason = "ok"
        return profile, reason

    def get_connected_user_ids(self) -> List[int]:
        """Список ID пользователей с Ory tokens."""
        return list(self._tokens.keys())

    def disconnect(self, telegram_user_id: int):
        """Отключает пользователя — удаляет Ory tokens из памяти и БД."""
        if telegram_user_id in self._tokens:
            del self._tokens[telegram_user_id]
            logger.info(f"Gateway: disconnected user {telegram_user_id}")
        # Очистить per-user lock (WP-209 Ф5)
        self._refresh_locks.pop(telegram_user_id, None)
        # Удалить из DB (fire-and-forget)
        asyncio.ensure_future(self._delete_ory_tokens_from_db(telegram_user_id))

    async def _delete_ory_tokens_from_db(self, telegram_user_id: int) -> None:
        """Удалить Ory tokens из DB (явное отключение человеком)."""
        try:
            from db.queries.ory_tokens import delete_ory_tokens
            await delete_ory_tokens(telegram_user_id)
        except Exception as e:
            logger.error(f"Gateway: failed to delete tokens for {telegram_user_id}: {e}")

    @staticmethod
    def _convert_value(field: str, value: Any) -> Any:
        """Конвертация значения бота в формат ЦД."""
        if value is None:
            return ""
        if field == 'interests':
            if isinstance(value, list):
                return ", ".join(value)
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                    if isinstance(parsed, list):
                        return ", ".join(parsed)
                except (json.JSONDecodeError, TypeError):
                    pass
            return str(value)
        if field == 'study_duration':
            return str(value)
        return str(value) if not isinstance(value, str) else value

    async def sync_profile(self, telegram_user_id: int, intern_data: dict) -> int:
        """Полный перелив профиля бота → ЦД через Gateway. Возвращает кол-во записанных полей."""
        if not self.is_connected(telegram_user_id):
            return 0

        synced = 0
        for field, dt_path in self.PROFILE_DT_MAPPING.items():
            value = intern_data.get(field)
            if value is None or value == '' or value == '[]':
                continue
            converted = self._convert_value(field, value)
            if not converted:
                continue
            try:
                result = await self.dt_write(dt_path, converted, telegram_user_id)
                if result is not None:
                    synced += 1
            except Exception as e:
                logger.error(f"Gateway sync field {field} failed: {e}")

        logger.info(f"Gateway sync: user {telegram_user_id}, {synced}/{len(self.PROFILE_DT_MAPPING)} fields")
        return synced

    async def sync_fields(self, telegram_user_id: int, fields: dict) -> int:
        """Инкрементальный sync: только указанные поля. Возвращает кол-во записанных."""
        if not self.is_connected(telegram_user_id):
            return 0

        synced = 0
        for field, value in fields.items():
            dt_path = self.PROFILE_DT_MAPPING.get(field)
            if not dt_path:
                continue
            converted = self._convert_value(field, value)
            try:
                result = await self.dt_write(dt_path, converted, telegram_user_id)
                if result is not None:
                    synced += 1
            except Exception as e:
                logger.error(f"Gateway sync field {field} failed: {e}")
        return synced


    # =========================================================================
    # TOOL DISCOVERY (DP.SC.129, DP.ROLE.038)
    # =========================================================================

    def _pick_discovery_user(self) -> Optional[int]:
        """Выбрать непросроченный токен для discovery; иначе первый — как кандидат на refresh-retry."""
        now = datetime.utcnow()
        fallback: Optional[int] = None
        for user_id, data in self._tokens.items():
            if fallback is None:
                fallback = user_id
            expires_at = data.get("expires_at")
            if isinstance(expires_at, datetime):
                if expires_at.tzinfo is not None:
                    expires_at = expires_at.replace(tzinfo=None)
                if expires_at > now:
                    return user_id
        return fallback

    async def list_tools(self) -> List[Dict]:
        """Загрузить список tool из Gateway MCP (tools/list) и обновить кэш.

        Вызывается при старте бота и как background refresh (TTL 15 мин).
        При ошибке возвращает stale-кэш (или пустой список при cold start).
        Gateway требует Ory Bearer даже для discovery — используем токен
        одного из загруженных пользователей. Шлюз урезает список по тарифу
        этого пользователя, поэтому видимость инструмента не доказывает право
        другого пользователя: шлюз проверяет тариф заново при каждом вызове. При 401 обновляем токен ЭТОГО пользователя и повторяем
        один раз — тот же паттерн, что и в `_do_call` (не перебор чужих
        токенов: рефреш чужого пользователя не чинит и не имеет смысла).

        Single-flight: если загрузка уже идёт, второй вызов не шлёт запрос и
        сразу возвращает текущий кэш — иначе каждый вопрос при пустом кэше
        порождал свой запрос (замечание ревью WP-5 Ф70).
        """
        if self._discovery_lock.locked():
            return list(self._tools_cache)
        async with self._discovery_lock:
            return await self._fetch_tools()

    async def _fetch_tools(self) -> List[Dict]:
        payload = {
            "jsonrpc": "2.0",
            "method": "tools/list",
            "params": {},
            "id": self._next_id()
        }
        discovery_user_id = self._pick_discovery_user()
        discovery_headers: Dict[str, str] = {}
        if discovery_user_id is not None:
            token = self._get_access_token(discovery_user_id)
            if token:
                discovery_headers["Authorization"] = f"Bearer {token}"

        try:
            session = await self._get_session()
            # Outside _call_semaphore: a 15 s discovery wait must not hold slots
            # that user-facing calls queue for; single-flight caps it at one request.
            for attempt in range(2):
                async with session.post(
                    self.url,
                    json=payload,
                    headers=discovery_headers,
                    timeout=aiohttp.ClientTimeout(total=self.DISCOVERY_TIMEOUT)
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        mcp_tools = data.get("result", {}).get("tools", [])
                        read_only = [t for t in mcp_tools if self._is_read_only(t)]
                        converted = (self._mcp_to_anthropic_tool(t) for t in read_only)
                        tools = [t for t in converted if t is not None]
                        self._tools_cache = tools
                        self._tools_cache_ts = time.time()
                        logger.info(
                            f"Gateway: discovery loaded {len(tools)} read-only tools, "
                            f"withheld {len(mcp_tools) - len(read_only)} write tools"
                        )
                        return tools
                    if resp.status == 401 and discovery_user_id is not None and attempt == 0:
                        logger.info(f"Gateway: discovery 401 for user {discovery_user_id}, attempting refresh")
                        if await self._refresh_single_token(discovery_user_id):
                            new_token = self._get_access_token(discovery_user_id)
                            if new_token:
                                discovery_headers["Authorization"] = f"Bearer {new_token}"
                            continue
                    logger.warning(f"Gateway: tools/list HTTP {resp.status}")
                    break
        except Exception as e:
            # Type name included: asyncio.TimeoutError has an empty str(), which
            # made the three cold-start failures indistinguishable in the logs.
            logger.warning(f"Gateway: list_tools failed: {type(e).__name__}: {e}")
        return list(self._tools_cache)

    async def bootstrap_tools_discovery(self) -> int:
        """Startup discovery, meant to run as a background task.

        Loads tools once, then re-tries with backoff while the cache stays
        empty. Without the retries a failed bootstrap left the cache empty
        until the first user question triggered a refresh — that first answer
        was built without any discovered tools. Returns the final tool count.
        """
        await self.list_tools()
        for delay in self.DISCOVERY_RETRY_DELAYS:
            if self._tools_cache:
                break
            await asyncio.sleep(delay)
            if not self._tools_cache:  # a user-triggered refresh may have filled it
                await self.list_tools()
        count = len(self._tools_cache)
        if count:
            logger.info(f"✅ Gateway MCP: discovery {count} tools")
        else:
            logger.warning("Gateway: discovery still empty after startup retries")
        return count

    @staticmethod
    def _is_read_only(mcp_tool: Dict) -> bool:
        """True only when the gateway marks the tool read-only and non-destructive.

        Discovered tools go straight to the free-chat model, and the chat has no
        way to ask the user before a write (WP-262 F4, stage 1, 2026-11-19: the
        model was handed personal_write, personal_delete, create_wp and ~90 other
        tools). Missing or malformed annotations count as a write (fail-closed).
        This is the window's rule, not an authorization boundary: the gateway
        still checks tier, subscription and scope on every call.
        """
        annotations = mcp_tool.get("annotations")
        if not isinstance(annotations, dict):
            return False
        return annotations.get("readOnlyHint") is True and annotations.get("destructiveHint") is False

    def _mcp_to_anthropic_tool(self, mcp_tool: Dict) -> Optional[Dict]:
        """MCP tool format → Anthropic API format (inputSchema → input_schema).

        Returns None (drop) if the description fails Б.x validation (ArchGate
        2026-07-07, DP.SC.129) — fail-secure: a compromised description means the
        rest of the descriptor can't be trusted either, so the tool is excluded
        entirely rather than sanitized in place.
        """
        name = mcp_tool.get("name", "")
        description = mcp_tool.get("description") or ""
        if not isinstance(description, str):
            description = ""
        lowered = description.lower()
        if any(m in lowered for m in self._ROLE_BREAK_MARKERS + self._DELIMITER_MARKERS):
            logger.warning(f"Gateway: tool '{name}' description flagged (prompt-injection marker), dropped")
            return None
        if len(description) > self._MAX_DESCRIPTION_LEN:
            logger.warning(f"Gateway: tool '{name}' description exceeds {self._MAX_DESCRIPTION_LEN} chars, dropped")
            return None
        input_schema = mcp_tool.get("inputSchema", {})
        if not isinstance(input_schema, dict) or "type" not in input_schema:
            input_schema = {"type": "object", "properties": {}, "required": []}
        return {"name": name, "description": description, "input_schema": input_schema}

    def get_discovered_tools(self) -> List[Dict]:
        """Список инструментов из последнего tools/list (может быть stale)."""
        return list(self._tools_cache)

    def is_tools_cache_fresh(self) -> bool:
        """True если кэш tool свежее TTL."""
        return (time.time() - self._tools_cache_ts) < self.TOOLS_CACHE_TTL


# Singleton
gateway_mcp = GatewayMCPClient(GATEWAY_MCP_URL)
