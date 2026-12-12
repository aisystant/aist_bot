"""Клиент разговорного агента платформы (iwe-interlocutor, РП-262 Ф4).

Бот остаётся тонким окном: при включённом флаге он отправляет вопрос агенту вместе с пропуском
самого человека и показывает готовый ответ. Права проверяет шлюз, роль и инструменты определяет
агент. Любой сбой агента возвращает None, и бот отвечает прежним путём (запасной до этапа 6).

Флаги (без перевыкладки кода, откат тем же способом):
  INTERLOCUTOR_URL         - адрес POST /v1/turn; пусто = выключено для всех.
  INTERLOCUTOR_THREAD_MODE - "1" = выпуск А (WP-262 Ф10): нить хранит агент, бот не шлёт историю и при
                             сбое агента сам не отвечает; иначе прежнее поведение.
  GATEWAY_READ_PASS        - "1" = (WP-262 F4 1b, ЧЕРНОВИК) бот не отдаёт агенту вход человека, а меняет его
                             на пропуск чтения у шлюза (до 15 мин, только чтение); иначе прежнее поведение.
  SECRETARY_PASS           - "1" = на каждый ход бот просит у шлюза разрешение окна (до 60 с) и кладёт его в
                             тело хода (`window_permission`); действует только вместе с GATEWAY_READ_PASS.
  BOT_WINDOW_KEY           - секрет окна для шлюза; обязателен, пока включён любой из двух флагов. Пусто при
                             включённом флаге = ошибка настройки: один раз пишется в журнал, ход получает
                             класс «временный сбой», вход человека агенту не уходит.
  Кому отвечает агент, решает вызывающий: всем, кто прошёл проверку подписки (WP-262 F4, 20.11).

Ответ агента `need_confirmation` (шлюз просит подтверждение) показывается как есть, запасной ответ
не подставляется.

В журнал пишутся только длительность и код исхода: вопросы, ответы, вход и пропуск не пишутся.
"""

import asyncio
import hashlib
import logging
import os
import time
import weakref
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger(__name__)

BUDGET_S = 55.0
MAX_HISTORY_PAIRS = 5
MAX_TEXT_CHARS = 4000
FORGET_TIMEOUT_S = 10.0
RETRY_PAUSE_S = 1.0

# Result classes of one turn (WP-262 F10). The class decides what the window does next.
KIND_ANSWER = "answer"              # agent answered: show it
KIND_AGENT_MESSAGE = "agent_message"  # agent text that must not be replaced (fallback_allowed=false)
KIND_NEED_CONFIRMATION = "need_confirmation"  # gateway asks the person to confirm: show text as is
KIND_NO_PASS = "no_pass"            # no pass or the agent asks to log in
KIND_RETRIABLE = "retriable"        # transport failure, 429/5xx, tool_timeout, source_unavailable
KIND_ERROR = "error"                # other 4xx (incl. 409), unexpected outcome or body
KIND_DISABLED = "disabled"          # no agent address

_RETRIABLE_OUTCOMES = ("tool_timeout", "source_unavailable")

# DRAFT gateway paths and agent id (WP-262 F4 1b): the final format comes with WP-560 P3 on 19.12.
PASS_READ_PATH = "/passes/read"
PASS_WINDOW_PERMISSION_PATH = "/passes/window-permission"
PASS_AGENT_ID = "iwe-interlocutor"
WINDOW_KEY_HEADER = "X-Window-Key"
PASS_REFRESH_MARGIN_S = 60.0
PASS_MAX_LIFETIME_S = 900.0
PASS_CACHE_MAX = 5000
CONFIRM_PATH_PREFIX = "/confirm/"  # DRAFT, like the other paths: final format with WP-560 P3
GATEWAY_TIMEOUT_S = 10.0


def is_enabled() -> bool:
    """Is the platform agent switched on (read from the environment on every call)."""
    return bool(os.getenv("INTERLOCUTOR_URL", "").strip())


def thread_mode_enabled() -> bool:
    """Release A switch: the agent keeps the thread, the bot does not send history (read on every call)."""
    return os.getenv("INTERLOCUTOR_THREAD_MODE", "").strip() == "1"


def read_pass_enabled() -> bool:
    """Switch: send the agent a read pass instead of the person's login (read on every call)."""
    return os.getenv("GATEWAY_READ_PASS", "").strip() == "1"


def secretary_pass_enabled() -> bool:
    """Switch: ask a window permission per turn. Effective only together with the read pass."""
    return read_pass_enabled() and os.getenv("SECRETARY_PASS", "").strip() == "1"


_chat_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()


def chat_lock(chat_id: int) -> asyncio.Lock:
    """One lock per person inside this bot process: a turn and a "forget" of the same chat do not overlap.

    A lock does not span several bot instances; the pilot rollout requires a single instance (F10).
    """
    lock = _chat_locks.get(chat_id)
    if lock is None:
        lock = asyncio.Lock()
        _chat_locks[chat_id] = lock
    return lock


def make_turn_id(chat_id: int, turn_ref: Optional[str] = None) -> str:
    """Retry key of one person's message. `turn_ref` is the Telegram message ("m<id>") or press ("c<id>"):
    a re-delivered update then gets the same key. Without it the key is created once per call."""
    return f"{chat_id}:{turn_ref}" if turn_ref else f"{chat_id}:{int(time.time() * 1000)}"


def build_history(pairs: Optional[List[Dict[str, str]]]) -> List[Dict[str, str]]:
    """Последние пары «вопрос - ответ» в форме контракта агента (роль user/assistant)."""
    items: List[Dict[str, str]] = []
    for pair in (pairs or [])[-MAX_HISTORY_PAIRS:]:
        question = (pair.get("q") or "").strip()[:MAX_TEXT_CHARS]
        answer = (pair.get("a") or "").strip()[:MAX_TEXT_CHARS]
        if question and answer:
            items.append({"role": "user", "text": question})
            items.append({"role": "assistant", "text": answer})
    return items


class HttpStatusError(Exception):
    """The agent answered with a non-200 status (the class of the failure depends on the code)."""

    def __init__(self, status: int):
        super().__init__(f"http {status}")
        self.status = status


async def _post_json(url: str, token: str, payload: Dict[str, Any], timeout_s: float) -> Optional[Dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            url, json=payload, headers={"Authorization": f"Bearer {token}"}
        ) as response:
            if response.status != 200:
                logger.warning("[Interlocutor] http %s", response.status)
                raise HttpStatusError(response.status)
            data = await response.json()
            return data if isinstance(data, dict) else None


async def _delete_json(url: str, token: str, timeout_s: float) -> Optional[Dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.delete(url, headers={"Authorization": f"Bearer {token}"}) as response:
            if response.status != 200:
                logger.warning("[Interlocutor] forget http %s", response.status)
                raise HttpStatusError(response.status)
            data = await response.json()
            return data if isinstance(data, dict) else None


def _gateway_origin() -> str:
    from config import GATEWAY_MCP_URL

    parts = urlsplit(GATEWAY_MCP_URL)
    return f"{parts.scheme}://{parts.netloc}"


def _gateway_origin_is_safe() -> bool:
    """The person's login goes to the pass endpoints only over https."""
    return urlsplit(_gateway_origin()).scheme == "https"


async def _gateway_post(url: str, token: str, window_key: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """POST to the gateway pass endpoints with the person's login and the window key (never logged)."""
    timeout = aiohttp.ClientTimeout(total=GATEWAY_TIMEOUT_S)
    headers = {"Authorization": f"Bearer {token}", WINDOW_KEY_HEADER: window_key}
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as response:
            if response.status != 200:
                logger.warning("[Interlocutor] gateway pass http %s", response.status)
                raise HttpStatusError(response.status)
            data = await response.json()
            return data if isinstance(data, dict) else None


# chat_id -> (read pass, expires_at unix seconds, sha256 of the person's login); process memory only
_pass_cache: Dict[int, Tuple[str, float, str]] = {}
_window_key_error_logged = False
_origin_error_logged = False


def forget_pass(chat_id: int) -> None:
    """Drop the cached read pass of a chat (the person signed out or the login changed)."""
    _pass_cache.pop(chat_id, None)


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _store_pass(chat_id: int, value: str, expires_at: float, fingerprint: str) -> None:
    capped = min(expires_at, time.time() + PASS_MAX_LIFETIME_S)
    _pass_cache.pop(chat_id, None)
    while len(_pass_cache) >= PASS_CACHE_MAX:
        _pass_cache.pop(next(iter(_pass_cache)))  # oldest insertion
    _pass_cache[chat_id] = (value, capped, fingerprint)


def _window_key() -> str:
    return os.getenv("BOT_WINDOW_KEY", "").strip()


def _pass_fresh(entry: Optional[Tuple[str, float, str]]) -> bool:
    return bool(entry) and entry[1] - PASS_REFRESH_MARGIN_S > time.time()


async def _person_token(chat_id: int) -> Tuple[Optional[str], Optional[str]]:
    """The person's login as today: (token, None) or (None, failure kind)."""
    from clients.gateway_mcp import gateway_mcp

    try:
        token = await gateway_mcp.access_token_for(chat_id)
    except Exception as exc:
        logger.warning("[Interlocutor] pass lookup failed: %s", type(exc).__name__)
        return None, KIND_RETRIABLE
    if token:
        return token, None
    if gateway_mcp.is_connected(chat_id):
        # Signed in, but the login could not be refreshed now (a temporary failure): not "no pass".
        logger.info("[Interlocutor] pass refresh failed for a signed-in user")
        return None, KIND_RETRIABLE
    logger.info("[Interlocutor] skipped: no url or no pass for user")
    return None, KIND_NO_PASS


def _window_key_or_misconfig() -> Optional[str]:
    """The window key, or None after one error-level log (a switch is on but the key is empty)."""
    global _window_key_error_logged
    key = _window_key()
    if not key and not _window_key_error_logged:
        _window_key_error_logged = True
        logger.error("[Interlocutor] BOT_WINDOW_KEY is empty while a pass switch is on: turns are refused")
    return key or None


def _origin_ok_or_misconfig() -> bool:
    global _origin_error_logged
    if _gateway_origin_is_safe():
        return True
    if not _origin_error_logged:
        _origin_error_logged = True
        logger.error("[Interlocutor] gateway origin is not https while a pass switch is on: turns are refused")
    return False


async def credential_for(chat_id: int) -> Tuple[Optional[str], Optional[str]]:
    """What the bot sends the agent for this chat: (credential, None) or (None, failure kind).

    Switch off: the person's login, exactly as before. Switch on: a read pass obtained at the gateway for
    that login, cached per chat until 60 s before expiry; the login itself is never sent to the agent.
    """
    if not read_pass_enabled():
        return await _person_token(chat_id)
    window_key = _window_key_or_misconfig()
    if window_key is None or not _origin_ok_or_misconfig():
        return None, KIND_RETRIABLE
    token, failure = await _person_token(chat_id)
    if token is None:
        if failure == KIND_NO_PASS:
            forget_pass(chat_id)  # signed out: the cached pass must not outlive the login
        return None, failure
    fingerprint = _fingerprint(token)
    cached = _pass_cache.get(chat_id)
    if cached and cached[2] == fingerprint and _pass_fresh(cached):
        return cached[0], None
    forget_pass(chat_id)
    url = _gateway_origin() + PASS_READ_PATH
    try:
        data = await _gateway_post(url, token, window_key, {"agent_id": PASS_AGENT_ID})
    except (aiohttp.ClientError, TimeoutError, ValueError, HttpStatusError) as exc:
        logger.warning("[Interlocutor] read pass failed: %s", type(exc).__name__)
        return None, _classify_exception(exc)
    value = data.get("pass") if data else None
    expires_at = data.get("expires_at") if data else None
    if not isinstance(value, str) or not value or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        logger.warning("[Interlocutor] read pass: malformed body")
        return None, KIND_ERROR
    _store_pass(chat_id, value, float(expires_at), fingerprint)
    return value, None


async def window_permission_for(chat_id: int) -> Optional[str]:
    """One-time window permission for a Secretary pass; None on any failure (the turn goes on without it)."""
    if not secretary_pass_enabled():
        return None
    window_key = _window_key_or_misconfig()
    if window_key is None or not _origin_ok_or_misconfig():
        return None
    token, _ = await _person_token(chat_id)
    if token is None:
        return None
    url = _gateway_origin() + PASS_WINDOW_PERMISSION_PATH
    try:
        data = await _gateway_post(url, token, window_key, {"agent_id": PASS_AGENT_ID})
    except (aiohttp.ClientError, TimeoutError, ValueError, HttpStatusError) as exc:
        logger.debug("[Interlocutor] window permission failed: %s", type(exc).__name__)
        return None
    value = data.get("permission") if data else None
    return value if isinstance(value, str) and value else None


@dataclass(frozen=True)
class TurnResult:
    kind: str
    data: Optional[Dict[str, Any]] = None
    ms: int = 0
    used_cached_pass: bool = False


def _classify(data: Optional[Dict[str, Any]]) -> str:
    outcome = data.get("outcome") if data else None
    has_text = bool(data) and isinstance(data.get("text"), str) and bool(data["text"].strip())
    if outcome == "need_confirmation" and has_text and read_pass_enabled():
        return KIND_NEED_CONFIRMATION
    if has_text and data.get("fallback_allowed") is False:
        return KIND_AGENT_MESSAGE
    if outcome == "answer" and has_text:
        return KIND_ANSWER
    if outcome == "need_login":
        return KIND_NO_PASS
    if outcome in _RETRIABLE_OUTCOMES:
        return KIND_RETRIABLE
    return KIND_ERROR


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, HttpStatusError):
        if exc.status in (401, 403):
            return KIND_NO_PASS  # the pass is not accepted: asking again will not help, sign in
        return KIND_RETRIABLE if exc.status == 429 or exc.status >= 500 else KIND_ERROR
    return KIND_RETRIABLE  # network, timeout, malformed body


async def turn(
    chat_id: int,
    question: str,
    history_pairs: Optional[List[Dict[str, str]]],
    language: str,
    turn_id: str,
    *,
    send_history: bool,
) -> TurnResult:
    """One agent turn with a classified result. `turn_id` is given by the caller so a retry reuses it."""
    url = os.getenv("INTERLOCUTOR_URL", "").strip()
    if not url:
        return TurnResult(KIND_DISABLED)
    payload: Dict[str, Any] = {
        "text": question[:MAX_TEXT_CHARS],
        "turn_id": turn_id,
        "language": language if language in ("ru", "en", "es", "fr") else "en",
        "budget_s": BUDGET_S,
    }
    if send_history:
        payload["history"] = build_history(history_pairs)
    result = await _turn_once(chat_id, url, payload)
    if result.kind == KIND_NO_PASS and result.used_cached_pass:
        # The cached pass was refused: drop it and try once with a fresh one.
        forget_pass(chat_id)
        result = await _turn_once(chat_id, url, payload)
    return result


async def _turn_once(chat_id: int, url: str, base_payload: Dict[str, Any]) -> TurnResult:
    cached_before = read_pass_enabled() and chat_id in _pass_cache
    token, failure = await credential_for(chat_id)
    if token is None:
        return TurnResult(failure or KIND_ERROR)
    used_cached = cached_before and chat_id in _pass_cache and _pass_cache[chat_id][0] == token
    payload = dict(base_payload)
    permission = await window_permission_for(chat_id)
    if permission:
        payload["window_permission"] = permission
    started = time.monotonic()
    try:
        data = await _post_json(url, token, payload, BUDGET_S + 5)
    except (aiohttp.ClientError, TimeoutError, ValueError, HttpStatusError) as exc:
        logger.warning("[Interlocutor] call failed: %s", type(exc).__name__)
        return TurnResult(
            _classify_exception(exc), None, int((time.monotonic() - started) * 1000), used_cached
        )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    logger.info("[Interlocutor] outcome=%s in %dms", data.get("outcome") if data else None, elapsed_ms)
    return TurnResult(_classify(data), data, elapsed_ms, used_cached)


async def ask(
    chat_id: int,
    question: str,
    history_pairs: Optional[List[Dict[str, str]]],
    language: str,
) -> Optional[Dict[str, Any]]:
    """Прежний вызов (режим выпуска А выключен). Возвращает ответ агента при коде «answer» с текстом, а также
    сообщение агента, которое нельзя подменять другим ответом (fallback_allowed=false: например, ключ человека
    к модели отклонён и любой другой ответ оплатила бы платформа). Иначе None."""
    result = await turn(
        chat_id, question, history_pairs, language, make_turn_id(chat_id), send_history=True
    )
    if result.kind in (KIND_ANSWER, KIND_AGENT_MESSAGE, KIND_NEED_CONFIRMATION):
        return result.data
    return None


def _thread_url(turn_url: str) -> str:
    base = turn_url.rstrip("/")
    return (base[: -len("/turn")] if base.endswith("/turn") else base) + "/thread"


async def forget(chat_id: int) -> str:
    """Ask the agent to delete the person's thread now. Returns "forgotten", "refused" (the agent could not
    delete: pass or source problem), "failed" (network/HTTP error) or "skipped" (nothing to call)."""
    url = os.getenv("INTERLOCUTOR_URL", "").strip()
    if not url:
        return "skipped"
    token, failure = await credential_for(chat_id)
    if token is None:
        return "skipped" if failure == KIND_NO_PASS else "failed"
    try:
        data = await _delete_json(_thread_url(url), token, FORGET_TIMEOUT_S)
    except (aiohttp.ClientError, TimeoutError, ValueError, HttpStatusError) as exc:
        logger.warning("[Interlocutor] forget failed: %s", type(exc).__name__)
        return "failed"
    return "forgotten" if data and data.get("outcome") == "forgotten" else "refused"


def _confirmation_url(data: Dict[str, Any]) -> Optional[str]:
    """The confirmation url only if it points into the gateway's own confirmation path (no foreign links)."""
    confirmation = data.get("confirmation")
    url = confirmation.get("url") if isinstance(confirmation, dict) else None
    if not isinstance(url, str):
        return None
    url = url.strip()
    return url if url.startswith(_gateway_origin() + CONFIRM_PATH_PREFIX) and not any(c.isspace() for c in url) else None


def confirmation_text(data: Dict[str, Any]) -> str:
    """PLAIN text of a need_confirmation outcome: the gateway text, then the checked url on its own line.

    Send it with no parse mode and no markdown conversion: `[x](https://evil)` and `_` stay literal.
    """
    text = (data.get("text") or "").strip()
    url = _confirmation_url(data)
    return f"{text}\n{url}" if url else text


def source_labels(sources: Any, limit: int = 2) -> List[str]:
    """Подписи источников для показа: ссылка или путь, иначе имя инструмента."""
    labels: List[str] = []
    for source in sources or []:
        if not isinstance(source, dict):
            continue
        label = source.get("ref") or source.get("tool")
        if isinstance(label, str) and label and label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return labels
